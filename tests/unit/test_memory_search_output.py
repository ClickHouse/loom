"""memory.search ranks what is settled and holds where the caller works above what does
not, through the real handler: the vector leg and the head read are faked."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory import store
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.app import after_write, recall_credit, retrieval, search_pages
from server.memory.app.loom_search import fanout
from server.memory.app.search import computed, handle_memory_search, handler, telemetry
from server.memory.domain.fact_scope import PROPOSED_TAG, ServeLine, rank_reasons
from server.memory.domain.request_repo import (
    set_request_branch,
    set_request_lineage,
    set_request_repo,
    set_request_repos,
)
from server.memory.domain.search_types import SearchHit
from server.memory.store import usage
from server.observability import consumer, invocation
from server.observability.consumer import SOURCE_SELF_REPORTED
from server.settings import settings
from server.transport.mcp_tools import why_note
from tests.unit._memory_search_pkg import patch_handler_name
from tests.unit._search_pages_fakes import PageStore
from tests.unit._search_plan import search_plan
from tests.unit.memory_search_fakes import install_search_fakes

HERE, ELSEWHERE = "repo:aaaaaaaaaa", "repo:bbbbbbbbbb"
SESSION, UNDECIDED = "scope:session", PROPOSED_TAG


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A caller in the repository `HERE`. `rows` is what the store holds, best first; `heads`
    adds to what the head read finds of a row."""
    env = install_search_fakes(monkeypatch)
    env.heads = {}

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        held = {(*h.identity, h.memory_key): h for h in env.hits_by_ns["ns"] if h.identity}
        return {
            k: {
                "version": 1,
                "status": "active",
                "tags": held[k[-4:]].tags,
                "content_sha256": k[-1],
                "memory_type": held[k[-4:]].memory_type,
            }
            | env.heads.get(k[-4:], env.heads.get(k[-1], {}))
            for k in keys
        }

    patch_handler_name(monkeypatch, "guidance_heads", heads)
    patch_handler_name(monkeypatch, "judged_heads", heads)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.3)
    monkeypatch.setattr(settings, "memory_search_code_changed_places", 3)
    set_request_repo(HERE)
    return env


@pytest.fixture
def pages(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """The store the searches of `world` park their pages in."""
    parked = PageStore()
    patch_handler_name(monkeypatch, "get_client", lambda: parked)
    monkeypatch.setattr(search_pages, "get_client", lambda: parked)


def _hold(world: SimpleNamespace, **rows: tuple[str, ...]) -> None:
    """Store a row of each key with its tags, best first; a session's row in `s-writer`."""
    world.hits_by_ns["ns"] = [
        SearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=f"fact about {key}",
            distance=0.1 + i / 100,
            rank_score=0.9 - i / 100,
            version=1,
            identity=("a", "-", "s-writer" if SESSION in tags else "-"),
            session_id="s-writer" if SESSION in tags else "",
            content_sha256=key,
            tags=list(tags),
        )
        for i, (key, tags) in enumerate(rows.items())
    ]


def _asked(**more: Any) -> MemorySearchInput:
    base = {"org": "o", "namespace": "ns", "agent": "a", "query": "what is the rule", "top_k": 3}
    return MemorySearchInput(**{**base, "auto_touch": False, **more})


def _keys(out: MemorySearchOutput) -> list[str]:
    return [h.memory_key for h in out.results]


async def _order(**more: Any) -> list[str]:
    return _keys(await handler.handle_memory_search_op(_asked(**more)))


@pytest.mark.parametrize("tags", [(UNDECIDED,), (SESSION,), (ELSEWHERE,)])
async def test_an_unsettled_row_ranks_below_the_next_three(
    world: SimpleNamespace, tags: tuple[str, ...]
) -> None:
    _hold(world, x=tags, a=(), b=(HERE,), c=(), d=())
    out = await handler.handle_memory_search_op(_asked(top_k=5))
    assert _keys(out) == ["a", "b", "c", "x", "d"]
    moved = out.results[3]
    assert moved.score_components["not_here_places"] == -3.0
    assert f"rank_score={moved.rank_score:.2f}" in moved.explanation
    assert "undecided_or_elsewhere-3" in why_note({"score_components": moved.score_components})


@pytest.mark.parametrize("tags", [(UNDECIDED,), (SESSION,), (ELSEWHERE,)])
@pytest.mark.parametrize("similarity", [0.90, 0.12])
async def test_a_named_row_outside_the_callers_scope_can_give_way_to_the_next_page(
    world: SimpleNamespace, tags: tuple[str, ...], similarity: float
) -> None:
    key = "accounts/review"
    _hold(world, **{key: tags, "accounts/local": (HERE,)})
    named, local = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(named, distance=1 - similarity, rank_score=similarity),
        local,
    ]
    assert await _order(query=key, top_k=1) == ["accounts/local"]
    out = await handler.handle_memory_search_op(_asked(query=key, top_k=2))
    assert _keys(out) == ["accounts/local", key]
    assert out.results[1].score_components["not_here_places"] == -1.0
    if similarity < settings.memory_search_abstain_threshold:
        assert out.results[1].below_threshold


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("elsewhere", [True, False])
@pytest.mark.parametrize("pooled", [True, False])
async def test_an_answer_by_key_uses_the_full_fact_when_a_chunk_outscores_it(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, elsewhere: bool, pooled: bool
) -> None:
    from server.memory.app.retrieval.pool import ChunkId, SetChunkRow, fold_set_chunks
    from server.memory.app.search import key_match

    key = "accounts/review"
    tags = (ELSEWHERE if elsewhere else HERE, "speaker:riley", "about:other")
    _hold(world, **{key: tags, "accounts/local": (HERE,)})
    fact, local = world.hits_by_ns["ns"]
    # the row and its chunk are stored in the namespace, as the legs read them
    fact = replace(fact, row_namespace="ns")
    chunk = replace(
        fact,
        source="chunk",
        memory_key=f"chunk:memory.set:{key}:0",
        parent_memory_key=key,
        distance=0.88,
        rank_score=0.12,
        tags=[],
        content_excerpt="One line from a passage.",
    )
    parent = SetChunkRow(("a", "-", "-"), 1, tags, "observed", True)
    hits = [chunk, replace(local, status="active")]
    if pooled:
        hits.append(replace(fact, status="active", rank_score=0.08, distance=0.92))
    world.hits_by_ns["ns"] = fold_set_chunks(
        hits,
        {ChunkId("a", "-", key, 0, chunk.chunk_sha256, "ns"): parent},
    )

    async def read(*_: Any) -> list[dict[str, Any]]:
        return [
            {
                "memory_key": key,
                "agent": "a",
                "user_id": "-",
                "session_id": "-",
                "version": 1,
                "similarity": 0.12,
                "status": "active",
                "content_excerpt": "The review is due every quarter.",
                "tags": list(tags),
                "verified": 1,
            }
        ]

    monkeypatch.setattr(key_match, "_named_rows", read)
    plan = await search_plan(org="o", namespace="ns", query=key, top_k=1)
    out = await handle_memory_search(fanout._memory_input(plan))
    served = fanout._served_memory(plan, fanout._searched("memory", out))
    payload = {"memory": served.section}
    fanout.answer_first(payload, "ns", named=served.named, moved=served.moved)
    (answer,) = payload["memory"]["results"]
    assert answer["memory_key"] == ("accounts/local" if elsewhere else key)
    if not elsewhere:
        assert (answer["speaker"], answer["about_other"], answer["status"]) == (
            "riley",
            True,
            "active",
        )
        assert answer["below_threshold"]
        assert out.results[0]._row_chunk is None
        assert out.results[0].content_excerpt == "The review is due every quarter."


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize(
    ("query", "similarity", "verified", "floor", "expected"),
    [
        ("AccountSweep", 0.12, False, -1.0, "guide"),
        ("AccountSweep", 0.12, True, -1.0, "accounts/review"),
        ("AccountSweep", 0.39, False, 0.38, "accounts/review"),
        ("AccountSweep", 0.32, False, 0.38, "guide"),
        ("accounts/review", 0.12, False, -1.0, "accounts/review"),
        ("accounts/review", 0.12, False, 0.38, "guide"),
        ("accounts/review", 0.39, True, 0.38, "accounts/review"),
    ],
)
async def test_a_name_the_answer_cannot_keep_leaves_room_for_a_strong_result(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    similarity: float,
    verified: bool,
    floor: float,
    expected: str,
) -> None:
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", floor)
    _hold(world, **{"guide": (HERE,), "accounts/review": (HERE,)})
    guide, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, status="active"),
        replace(
            named,
            status="active",
            distance=1.0 - similarity,
            rank_score=similarity,
            content_excerpt="Read the reconciliation report when AccountSweep fires.",
            verified=verified,
        ),
    ]
    for k in (1, 2):
        assert await _leading_answer(query, k) == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("similarity", [0.12, 0.65])
async def test_a_warned_key_can_still_free_a_place_for_distinct_evidence(
    world: SimpleNamespace,
    similarity: float,
) -> None:
    key = "accounts/review"
    _hold(world, **{"guide": (HERE,), "other": (HERE,), key: (HERE,)})
    guide, other, named = world.hits_by_ns["ns"]
    text = "Checking the regional payment journal."
    world.hits_by_ns["ns"] = [
        replace(guide, status="active", content_excerpt=text),
        replace(other, status="active", content_excerpt="Review the load balancer first."),
        replace(
            named,
            status="active",
            content_excerpt=text,
            rank_score=similarity,
            distance=1 - similarity,
        ),
    ]
    plan = await search_plan(org="o", namespace="ns", query=key, top_k=2)
    out = await handle_memory_search(fanout._memory_input(plan))
    answer = fanout._served_memory(plan, fanout._searched("memory", out))
    assert [h["memory_key"] for h in answer.section["results"]] == [key, "other"]
    assert not out.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize(
    ("query", "score"),
    [
        ("spike in inbound logs", 0.12),
        ("spike in inbound logs", 0.60),
        ("accounts/review", 0.12),
        ("AccountSweep", 0.12),
    ],
)
@pytest.mark.parametrize(
    "edit",
    ["wording", "tags", "review", "disputed", "timeout", "behind", "older_tags", "reindexed"],
)
async def test_a_named_answer_needs_a_current_head(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    score: float,
    edit: str,
) -> None:
    from server.memory.store.rows import reemit_version, version_over

    key = "accounts/review"
    _hold(world, **{"guide": (HERE,), key: (HERE,)})
    guide, named = world.hits_by_ns["ns"]
    versions = {
        "behind": 3,
        "older_tags": version_over(2, drawn=2),
        "reindexed": reemit_version({"version": 2}),
    }
    world.hits_by_ns["ns"] = [
        replace(
            guide,
            status="active",
            content_sha256="d" * 64,
            content_excerpt="Review the agent network first.",
        ),
        replace(
            named,
            status="active",
            verified=True,
            version=versions.get(edit, 1),
            content_sha256="a" * 64,
            distance=1.0 - score,
            rank_score=score,
            content_excerpt="AccountSweep: For a spike in inbound logs, check the reconciliation report first.",
        ),
    ]
    world.heads["guide"] = {"content_sha256": "d" * 64}
    world.heads[key] = {
        "version": 2,
        "content_sha256": ("b" if edit in ("wording", "behind") else "a") * 64,
        "status": "conflicted" if edit == "disputed" else "active",
        "tags": ["old"] if edit == "older_tags" else [HERE],
        "verified_by": "reviewer"
        if edit in ("tags", "disputed", "older_tags", "reindexed")
        else "",
        "verified_sha256": "a" * 64
        if edit in ("tags", "disputed", "older_tags", "reindexed")
        else "",
    }
    if edit == "timeout":

        async def timeout(keys: Any) -> dict[Any, Any]:
            raise TimeoutError

        patch_handler_name(monkeypatch, "guidance_heads", timeout)
        patch_handler_name(monkeypatch, "judged_heads", timeout)
    for k in (1, 2):
        original = edit in ("tags", "reindexed") or (edit == "review" and query == key)
        if score == 0.60:
            assert (await _order(query=query, top_k=k))[0] == (key if original else "guide")
        assert await _leading_answer(query, k) == (key if original else "guide")


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("size", [1, 2, 3])
@pytest.mark.parametrize("minimum", [0, 14, 15, 50, 100])
async def test_short_named_answers_respect_the_body_floor_on_every_page(
    world: SimpleNamespace, size: int, minimum: int
) -> None:
    key = "accounts/review"
    _hold(world, **{"guide": (HERE,), "runbook": (HERE,), key: (HERE,)})
    guide, other, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(
            h,
            status="active",
            content_excerpt=f"Read this {h.memory_key} to check the account and review the details.",
        )
        for h in (guide, other)
    ] + [
        replace(
            named,
            status="active",
            content_excerpt="  Review it now.   ",
            distance=0.78,
            rank_score=0.22,
        )
    ]
    expected = ([key] if minimum <= 14 else []) + (["guide", "runbook"] if minimum <= 50 else [])
    page = ""
    seen: list[str] = []
    for _ in range(4):
        out = await handler.handle_memory_search_op(
            _asked(query=key, top_k=size, min_body_chars=minimum, page=page, paging=True)
        )
        assert _keys(out) == expected[len(seen) : len(seen) + size]
        seen.extend(_keys(out))
        assert bool(out.next_page) == (len(seen) < len(expected))
        if not out.next_page:
            break
        page = out.next_page
    assert seen == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("move", ["disabled", "all_requested"])
@pytest.mark.parametrize("edited", [False, True])
async def test_refilling_a_lost_match_does_not_need_a_scope_demotion(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, move: str, edited: bool
) -> None:
    key = "accounts/review"
    _hold(world, **{"guide": (HERE,), key: (HERE,)})
    guide, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, status="active", content_sha256="d" * 64, content_excerpt="Read the guide."),
        replace(
            named,
            status="active",
            version=1,
            content_sha256="a" * 64,
            distance=0.88,
            rank_score=0.12,
            content_excerpt="Check the account.",
        ),
    ]
    world.heads["guide"] = {"content_sha256": "d" * 64}
    world.heads[key] = {"version": 2, "content_sha256": ("b" if edited else "a") * 64}
    monkeypatch.setattr(
        settings, "memory_search_code_changed_places", 0 if move == "disabled" else 3
    )
    tags = [HERE, UNDECIDED, SESSION] if move == "all_requested" else []
    for k in (1, 2):
        plan = await search_plan(org="o", namespace="ns", query=key, top_k=k, tags=tags)
        request = fanout._memory_input(plan)
        if move == "all_requested":
            assert not request._ranks_settled
        out = await handle_memory_search(request)
        assert _keys(out)[:1] == (["guide"] if edited else [key])
        if edited:
            assert not out.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("mode", ["always", "gated"])
@pytest.mark.parametrize("size", [1, 2])
async def test_a_lost_name_can_leave_a_warned_result_on_the_first_memory_page(
    world: SimpleNamespace, mode: str, size: int
) -> None:
    key = "accounts/review"
    _hold(world, **{"guide": (HERE,), key: (HERE,)})
    guide, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(
            guide,
            status="active",
            distance=0.74,
            rank_score=0.26,
            content_excerpt="Review the invoice details.",
        ),
        replace(
            named,
            status="active",
            content_sha256="a" * 64,
            distance=0.88,
            rank_score=0.12,
            content_excerpt="Check the payments.",
        ),
    ]
    world.heads[key] = {"version": 2, "content_sha256": "b" * 64}
    out = await handler.handle_memory_search_op(
        _asked(query=key, top_k=size, paging=True, floor_mode="drop", key_match_mode=mode)
    )
    assert _keys(out) == ["guide"]
    assert out.results[0].below_threshold
    assert not out.next_page


def _stale_key(
    monkeypatch: pytest.MonkeyPatch, key: str, *, session: str | None = None
) -> list[str]:
    """Validate the first page against Postgres, where only this key changed."""
    from server.memory.app.search import pg_validation

    validate = pg_validation.validate
    seen: list[str] = []

    async def stale(org: str, namespace: str, hits: list[Any]) -> list[bool]:
        return [
            h.memory_key == key and (session is None or (h.session_id or "") == session)
            for h in hits
        ]

    async def validate_page(ctx: Any) -> list[Any]:
        seen.extend(h.memory_key for h in ctx.final_hits)
        with monkeypatch.context() as patch:
            patch.setattr(pg_validation.pg, "enabled", lambda: True)
            return await validate(ctx)

    monkeypatch.setattr(pg_validation, "stale_flags", stale)
    monkeypatch.setattr(pg_validation, "validate", validate_page)
    return seen


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("postgres", [True, False])
@pytest.mark.parametrize("paging", [True, False])
@pytest.mark.parametrize("cap", [0, 1, 2])
@pytest.mark.parametrize("stale", ["obsolete", "guide"])
@pytest.mark.parametrize("same_text", [True, False])
async def test_a_name_refill_counts_surviving_sessions_of_each_key(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    paging: bool,
    cap: int,
    stale: str,
    same_text: bool,
) -> None:
    monkeypatch.setattr(settings, "memory_search_per_key_cap", cap)
    _hold(world, obsolete=(HERE,), guide=(HERE,), other=(HERE,), fallback=(HERE,))
    obsolete, guide, second, fallback = world.hits_by_ns["ns"]
    rows = [
        replace(obsolete, content_excerpt="AccountSweep checks for an open incident."),
        replace(guide, content_excerpt="AccountSweep opens the bank ledger."),
        replace(
            second,
            memory_key="guide",
            identity=("a", "-", "s2"),
            session_id="s2",
            content_excerpt="AccountSweep shows the monthly reconciliation report.",
        ),
        replace(
            fallback,
            content_excerpt="AccountSweep shows the monthly reconciliation report."
            if same_text
            else "Read the reconciliation guide.",
        ),
    ]
    world.hits_by_ns["ns"] = [replace(hit, status="active") for hit in rows]
    target = ("a", "-", "-", stale)
    world.heads[target] = {"version": 2, "content_sha256": "changed"}
    already = {"obsolete": "guide", "guide": "obsolete"}[stale]
    if postgres:
        _stale_key(monkeypatch, stale, session="")
    out = await handler.handle_memory_search_op(
        _asked(
            query="AccountSweep",
            top_k=2,
            retrieval_budget="deep",
            key_match_mode="always",
            paging=paging,
        )
    )
    expect = [already, "fallback" if stale == "obsolete" and cap == 1 else "guide"]
    assert _keys(out) == expect
    if expect[1] == "guide":
        assert out.results[1].session_id == "s2"


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("postgres", [True, False])
@pytest.mark.parametrize("paging", [True, False])
@pytest.mark.parametrize("cap", [0, 1, 2])
@pytest.mark.parametrize("same_text", [True, False])
async def test_a_surviving_name_counts_when_an_ordinary_row_goes_stale(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    paging: bool,
    cap: int,
    same_text: bool,
) -> None:
    monkeypatch.setattr(settings, "memory_search_per_key_cap", cap)
    _hold(world, guide=(HERE,), obsolete=(HERE,), second=(HERE,), fallback=(HERE,))
    guide, obsolete, second, fallback = world.hits_by_ns["ns"]
    rows = [
        replace(guide, content_excerpt="AccountSweep opens the bank ledger."),
        replace(obsolete, content_excerpt="Obsolete instructions for cross-country transfers."),
        replace(
            second,
            memory_key="guide",
            identity=("a", "-", "s2"),
            session_id="s2",
            content_excerpt="Read the reconciliation guide."
            if same_text
            else "AccountSweep shows the monthly reconciliation report.",
        ),
        replace(fallback, content_excerpt="Read the reconciliation guide."),
    ]
    world.hits_by_ns["ns"] = [replace(hit, status="active") for hit in rows]
    world.heads["obsolete"] = {"version": 2, "content_sha256": "changed"}
    if postgres:
        _stale_key(monkeypatch, "obsolete", session="")
    out = await handler.handle_memory_search_op(
        _asked(
            query="AccountSweep",
            top_k=2,
            retrieval_budget="deep",
            key_match_mode="always",
            paging=paging,
        )
    )
    assert _keys(out) == ["guide", "fallback" if cap == 1 else "guide"]
    if cap != 1:
        assert out.results[1].session_id == "s2"


@pytest.mark.parametrize("limit", ["key", "summary", "session"])
@pytest.mark.parametrize("first", ["held", "replacement"])
def test_a_limited_row_cannot_hide_an_available_copy(
    world: SimpleNamespace, limit: str, first: str
) -> None:
    from server.memory.app.search.knobs import fill_places

    _hold(world, guide=(HERE,), blocked=(HERE,), backup=(HERE,), later=(HERE,))
    guide, blocked, backup, later = world.hits_by_ns["ns"]
    guide = replace(
        guide,
        score_components={"named_match": 1.0},
        session_id="busy",
        source="summary" if limit == "summary" else "fact",
    )
    blocked = replace(
        blocked,
        memory_key="guide" if limit == "key" else "blocked",
        identity=("a", "-", "busy" if limit == "session" else "other"),
        session_id="busy" if limit == "session" else "other",
        source="summary" if limit == "summary" else "fact",
        content_excerpt="How to start a review",
    )
    backup = replace(backup, content_excerpt=blocked.content_excerpt, session_id="free")
    later = replace(later, session_id="other")
    held, ranked = (
        ([guide], [blocked, backup, later])
        if first == "held"
        else ([], [guide, blocked, backup, later])
    )
    out = fill_places(_asked(summary_cap=1), held, ranked, 3, session_cap=1, per_key_cap=1)
    assert [h.memory_key for h in [*held, *out]] == ["guide", "backup", "later"]


@pytest.fixture
def decision_versions(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    from server.memory.store.dedup import SupersededSuccessor

    links = {"old": "new"}

    async def successors(org: str, rows: list[Any], *, scope: Any) -> list[SupersededSuccessor]:
        return [
            SupersededSuccessor.from_row(
                row._asdict()
                | {
                    "superseded_by": "an-id",
                    "successor_key": links[row.memory_key],
                    "superseded_at": "2026-09-10",
                }
            )
            for row in rows
            if row.memory_key in links
        ]

    monkeypatch.setattr(settings, "memory_search_min_similarity", 0.25)
    monkeypatch.setattr(store, "superseded_successors", successors)
    _hold(world, first=(HERE,), new=(HERE,), old=(HERE,))
    return links


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("size", [1, 2, 3, 4])
@pytest.mark.parametrize("path", ["direct", "weak", "chain", "oldest_first", "split", "precision"])
async def test_unified_search_keeps_a_requested_predecessor_on_a_later_page(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    size: int,
    path: str,
    decision_versions: dict[str, str],
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from tests.unit._search_plan import plan_of

    async def empty(self: Any, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    qualifies = path != "weak"
    chain = path in ("chain", "oldest_first", "split", "precision")
    if chain:
        decision_versions["new"] = "first"
        world.heads["new"] = {"status": "superseded"}
    monkeypatch.setattr(
        settings, "mcp_loom_search_precision_floor", 0.6 if path in ("weak", "precision") else -1.0
    )
    monkeypatch.setattr(PageStore, "query_all", empty, raising=False)
    world.heads["old"] = {"status": "superseded"}
    first, new, old = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(
            first,
            status="active",
            memory_type="decision",
            distance=0.19,
            rank_score=0.81,
            content_excerpt="AccountSweep stores invoices for twelve months.",
        ),
        replace(
            new,
            status="superseded" if chain else "active",
            memory_type="decision",
            distance=0.88 if chain else (0.11 if qualifies else 0.65),
            rank_score=0.12 if chain else new.rank_score,
            content_excerpt="The active engine uses new embedded stores.",
        ),
        replace(
            old,
            status="superseded",
            memory_type="decision",
            distance=0.9,
            rank_score=0.1,
            content_excerpt="The previous store was centralized.",
        ),
    ]
    if path == "oldest_first":
        current, middle, oldest = world.hits_by_ns["ns"]
        world.hits_by_ns["ns"] = [
            current,
            replace(oldest, rank_score=0.12, distance=0.88),
            replace(middle, rank_score=0.10, distance=0.90),
        ]
    expected = ["first", "new", "old"]
    if path in ("split", "precision"):
        # The oldest result can earn the last slot before its successor.
        current, previous, oldest = world.hits_by_ns["ns"]
        decision_versions.update(middle="new", old="middle")
        world.heads["middle"] = {"status": "superseded"}
        world.hits_by_ns["ns"] = [
            current,
            replace(oldest, rank_score=0.20, distance=0.60 if path == "precision" else 0.80),
            replace(
                oldest,
                memory_key="middle",
                content_excerpt="The migration used a bridge.",
                rank_score=0.15,
                distance=0.85,
                content_sha256="middle",
            ),
            replace(previous, rank_score=0.10, distance=0.90),
        ]
        expected = ["first", "new", "middle", "old"]
    page = ""
    found, shown = [], []
    for _ in range(len(expected)):
        plan = plan_of(
            SearchInput(
                org="o",
                namespace="ns",
                query="AccountSweep",
                top_k=size,
                include_superseded=True,
                page=page,
            )
        )
        out = await handle_memory_search(fanout._memory_input(plan))
        found.extend(_keys(out))
        served = fanout._served_memory(plan, fanout._searched("memory", out))
        payload = {"memory": served.section}
        fanout.answer_first(
            payload, "ns", named=served.named, moved=served.moved, earlier=served.earlier
        )
        assert "_page_successors" not in out.model_dump()
        if page and "old" in _keys(out):
            assert bool(served.earlier) is qualifies
        rendered = [row["memory_key"] for row in payload["memory"]["results"]]
        if path == "precision":
            # Within a page an unflagged match can precede a flagged one.
            assert sorted(rendered) == sorted(_keys(out))
        shown.extend(rendered)
        if not out.next_page:
            break
        page = out.next_page
    if path == "precision" and size == 4:
        assert sorted(found) == sorted(expected) and found[0] == "first"
    else:
        assert found == expected
    if path == "precision":
        assert shown[0] == "first" and sorted(shown) == sorted(expected)
    else:
        assert shown == (found if qualifies else ["first"])


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("rule", ["session", "included", "margin", "later_margin"])
@pytest.mark.parametrize("size", [1, 2, 4])
async def test_only_a_visible_decision_can_explain_a_later_result(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    rule: str,
    size: int,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from tests.unit._search_plan import NO_DEADLINE, plan_of

    async def empty(self: Any, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.6)
    monkeypatch.setattr(PageStore, "query_all", empty, raising=False)
    scoped = rule in ("session", "included")
    _hold(
        world, first=(HERE,), new=(HERE, SESSION) if scoped else (HERE,), spare=(HERE,), old=(HERE,)
    )
    world.heads["old"] = {"status": "superseded"}
    first, new, spare, old = world.hits_by_ns["ns"]
    rows = [
        replace(first, memory_type="decision", status="active", distance=0.09, rank_score=0.91),
        replace(
            new,
            memory_type="decision",
            status="active",
            distance=0.12 if scoped else 0.35,
            rank_score=0.88,
        ),
        replace(spare, memory_type="decision", status="active", distance=0.16, rank_score=0.84),
        replace(old, memory_type="decision", status="superseded", distance=0.90, rank_score=0.10),
    ]
    if rule == "later_margin":
        rows[:0] = [
            replace(
                rows[0],
                memory_key=k,
                content_sha256=k,
                content_excerpt=k,
                rank_score=s,
                distance=1.0 - s,
            )
            for k, s in [("earlier", 0.98), ("second", 0.96)]
        ]
    world.hits_by_ns["ns"] = rows
    shown: list[str] = []
    page = ""
    for _ in range(len(rows)):
        asked = SearchInput(
            org="o",
            namespace="ns",
            query="AccountSweep",
            top_k=size,
            sections=["memory"],
            include_superseded=True,
            include_scoped=rule == "included",
            page=page,
        )
        plan = replace(plan_of(asked), sections=frozenset({"memory"}))
        payload, _ = await fanout.search_sections(plan, NO_DEADLINE)
        section = payload["memory"]
        shown.extend(hit["memory_key"] for hit in section["results"])
        if not section.get("cut"):
            break
        page = section["cut"]["next"]["arguments"]["page"]
    assert "first" in shown and "spare" in shown
    assert ("new" in shown) == (rule == "included" or (not scoped and size == 1))
    assert ("old" in shown) == ("new" in shown)


def _hold_decisions_for_paging(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    state: str,
    size: int,
) -> None:
    async def empty(self: Any, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.6)
    monkeypatch.setattr(PageStore, "query_all", empty, raising=False)
    _hold(world, first=(HERE,), new=(HERE,), spare=(HERE,), old=(HERE,))
    world.heads["old"] = {"status": "superseded"}
    first, new, spare, old = world.hits_by_ns["ns"]
    if state == "replaced":
        new = replace(new, content_sha256="a" * 64)
        world.heads["new"] = {"version": 1, "content_sha256": "a" * 64}
    chain = state == "chain"
    if chain:
        decision_versions["new"] = "first"
        world.heads["new"] = {"status": "superseded"}
    world.hits_by_ns["ns"] = [
        replace(
            first,
            memory_type="decision",
            content_excerpt="AccountSweep stores invoices.",
            distance=0.09,
            rank_score=0.91,
        ),
        replace(
            new,
            memory_type="decision",
            status="superseded" if chain else "active",
            distance=0.7 if chain else 0.12,
            rank_score=0.88,
        ),
        replace(spare, memory_type="decision", distance=0.16, rank_score=0.84),
        replace(old, memory_type="decision", status="superseded", distance=0.9, rank_score=0.1),
    ]
    if size == 3:
        world.hits_by_ns["ns"].insert(
            0,
            replace(
                first,
                memory_key="extra",
                content_sha256="extra",
                content_excerpt="Extra",
                distance=0.02,
                rank_score=0.98,
            ),
        )


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("size", [1, 2, 3])
@pytest.mark.parametrize(
    "state", ["live", "edited", "replaced", "deleted", "stale", "chain", "scoped", "include_scoped"]
)
async def test_a_later_page_rechecks_an_answer_the_reader_already_saw(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    size: int,
    state: str,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from tests.unit._search_plan import NO_DEADLINE, plan_of

    _hold_decisions_for_paging(
        world, monkeypatch, decision_versions, "replaced" if "scoped" in state else state, size
    )
    shown: list[str] = []
    page = ""
    for _ in range(5):
        asked = SearchInput(
            org="o",
            namespace="ns",
            query="AccountSweep",
            top_k=size,
            sections=["memory"],
            include_superseded=True,
            include_scoped=state == "include_scoped",
            page=page,
        )
        plan = replace(plan_of(asked), sections=frozenset({"memory"}))
        payload, _ = await fanout.search_sections(plan, NO_DEADLINE)
        section = payload["memory"]
        keys = [row["memory_key"] for row in section["results"]]
        shown.extend(keys)
        if "new" in keys:
            assert "old" not in shown
            if "scoped" in state:
                world.heads["new"].update(version=2, tags=[HERE, SESSION])
            elif state == "replaced":
                world.heads["new"] = {"version": 1, "content_sha256": "b" * 64}
            elif state in ("edited", "chain"):
                world.heads["new"] = {"version": 2, "content_sha256": "changed"}
            elif state == "deleted":
                world.heads["new"] = {"status": "deleted"}
            elif state == "stale":
                _stale_key(monkeypatch, "new")
        if not section.get("cut"):
            break
        page = section["cut"]["next"]["arguments"]["page"]
    expected = ["first", "new", "spare"]
    if size == 3:
        expected.append("extra")
    if state in {"live", "include_scoped"}:
        expected.append("old")
    assert sorted(shown) == sorted(expected)


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("kept", [0, 1, 2])
@pytest.mark.parametrize("changed", [False, True])
async def test_a_reply_cut_keeps_a_decision_chain_across_read_windows(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    kept: int,
    changed: bool,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "chain", 4)
    first, _, _, old = world.hits_by_ns["ns"]
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.5)
    # The weakest link is the one that the current decision replaced.
    # An earlier decision can rank high enough to precede its successor.
    world.hits_by_ns["ns"] = [first]
    for i, score in enumerate([0.49, 0.46, 0.43, 0.40, 0.37, 0.34]):
        key = f"p{i}"
        world.hits_by_ns["ns"].append(
            replace(
                old,
                memory_key=key,
                content_excerpt=f"earlier path {key}",
                distance=1 - score,
                rank_score=score,
                content_sha256=key,
            )
        )
        decision_versions[key] = f"p{i + 1}" if i < 5 else "first"
        world.heads[key] = {"status": "superseded"}
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=7,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
    )
    out = await handle_search(asked)
    assert len(out._memory_hits) == 7
    assert all(not h.get("below_threshold") for h in out.model_dump()["memory"]["results"])
    monkeypatch.setattr(parked, "current_budget", lambda: SimpleNamespace(chars=2000))
    more = await parked.park(
        op="search.query", auth=None, input=asked, result=out, kept=kept, dropped=7 - kept
    )
    assert more
    if changed:
        world.heads["p3"].update(status="deleted")
    seen = [h.memory_key for h in out._memory_hits[:kept]]
    for _ in range(7):
        if not more:
            break
        request = SearchInput.model_validate(more.arguments)
        page = await handle_search(request)
        assert all(not h.get("below_threshold") for h in page.model_dump()["memory"]["results"])
        seen.extend(h.memory_key for h in page._memory_hits)
        more = await parked.park(
            op="search.query",
            auth=None,
            input=request,
            result=page,
            kept=len(page._memory_hits),
            dropped=0,
        )
    assert not more
    expected = ["first", "p5", "p4"]
    if not changed:
        expected += ["p3", "p2", "p1", "p0"]
    assert seen == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("skipped", [False, True])
async def test_the_ranked_page_follows_a_decision_cut_from_the_reply(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    skipped: bool,
) -> None:
    """Only a decision the reader saw can admit the predecessor on the ranked page."""
    from server.core.read_envelope import ReplyBudget, bind_budget
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.api.ops_loom_search import search
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search
    from server.transport.reply_budget import HTTP_MEASURE, fit_answer

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "replaced", 2)
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=2,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
    )
    out = await handle_search(asked)
    assert [h.memory_key for h in out._memory_hits] == ["first", "new"]
    payload = out.model_dump(mode="json")
    assert payload["memory"]["cut"]["next"]
    limit = HTTP_MEASURE.whole(payload) - 50
    with bind_budget(ReplyBudget(limit, "call")):
        fitted = await fit_answer(
            search, out, payload, input_obj=asked, auth=None, measure=HTTP_MEASURE
        )
    assert HTTP_MEASURE.whole(fitted.payload) <= limit
    assert [h["memory_key"] for h in fitted.payload["memory"]["results"]] == ["first"]
    # The ranked continuation is deferred. A short reply need only fit the visible one.
    tight = HTTP_MEASURE.whole(fitted.payload) + 120
    assert tight < HTTP_MEASURE.whole(payload)
    with bind_budget(ReplyBudget(tight, "call")):
        fitted = await fit_answer(
            search, out, payload, input_obj=asked, auth=None, measure=HTTP_MEASURE
        )
    assert HTTP_MEASURE.whole(fitted.payload) <= tight
    assert [h["memory_key"] for h in fitted.payload["memory"]["results"]] == ["first"]
    if skipped:
        world.heads["new"].update(version=2, tags=[HERE, SESSION])
    reply = await handle_search(
        SearchInput.model_validate(fitted.payload["cut"]["next"]["arguments"])
    )
    assert [h.memory_key for h in reply._memory_hits] == ([] if skipped else ["new"])
    if skipped:
        world.heads["new"].update(version=3, tags=[HERE])
    section = reply.model_dump()["memory"]
    assert "cut" not in fitted.payload["memory"]
    args = {"org": "o", **section["cut"]["next"]["arguments"]}
    page = await handle_search(SearchInput.model_validate(args))
    assert [h.memory_key for h in page._memory_hits] == (["spare"] if skipped else ["spare", "old"])


def _independent_decisions(world: SimpleNamespace, spare: SearchHit) -> list[SearchHit]:
    others = []
    for i in range(10):
        name = f"spare{i}"
        world.heads[name] = {}
        others.append(
            replace(
                spare,
                memory_key=name,
                distance=0.15 + i / 1000,
                rank_score=0.85 - i / 1000,
                content_sha256=name,
                content_excerpt=f"An independent decision {i}",
            )
        )
    return others


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize(
    ("hidden", "unavailable"), [("spare0", False), ("new", False), ("spare0", True)]
)
async def test_a_second_reply_cut_keeps_the_pending_ranked_page(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    hidden: str,
    unavailable: bool,
) -> None:
    """The earlier decision is on the ranked page. Its replacement is on the last reply."""
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "replaced", 4)
    first, new, spare, old = world.hits_by_ns["ns"]
    others = _independent_decisions(world, spare)
    new = replace(new, rank_score=0.8435, distance=0.1565)
    world.hits_by_ns["ns"] = [first, *others[:7], new, *others[7:], old]
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=9,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
    )
    out = await handle_search(asked)
    assert [h.memory_key for h in out._memory_hits] == [
        "first",
        *[h.memory_key for h in others[:7]],
        "new",
    ]
    monkeypatch.setattr(parked, "current_budget", lambda: SimpleNamespace(chars=2000))
    more = await parked.park(
        op="search.query", auth=None, input=asked, result=out, kept=1, dropped=8
    )
    assert more
    monkeypatch.setattr(parked, "current_budget", lambda: SimpleNamespace(chars=None))
    world.heads[hidden].update(version=2, tags=[HERE, SESSION])
    request = SearchInput.model_validate(more.arguments)
    page = await handle_search(request)
    shown = [h.memory_key for h in page._memory_hits]
    assert len(shown) == 7 and hidden not in shown
    if unavailable:
        from unittest.mock import AsyncMock

        from server.core.read_envelope import ReplyBudget, bind_budget
        from server.memory.api.ops_loom_search import search
        from server.transport.reply_budget import CUT_NEXT_DROPPED, HTTP_MEASURE, fit_answer

        monkeypatch.setattr(
            search_pages, "store_page", AsyncMock(side_effect=OSError("unavailable"))
        )
        payload = page.model_dump(mode="json")
        assert payload["memory"]["cut"]["next"]
        with bind_budget(ReplyBudget(HTTP_MEASURE.whole(payload) - 64, "call")):
            fitted = await fit_answer(
                search, page, payload, input_obj=request, auth=None, measure=HTTP_MEASURE
            )
        assert 0 < len(fitted.payload["memory"]["results"]) < len(shown)
        assert not fitted.payload["cut"].get("next")
        assert f"search.query: {CUT_NEXT_DROPPED} (OSError)" in fitted.payload["degraded"]
        assert "cut" not in fitted.payload["memory"]
        return
    more = await parked.park(
        op="search.query", auth=None, input=request, result=page, kept=3, dropped=4
    )
    assert more
    last = await handle_search(SearchInput.model_validate(more.arguments))
    assert [h.memory_key for h in last._memory_hits] == shown[3:]
    world.heads[hidden].update(version=3, tags=[HERE])
    args = {"org": "o", **last.model_dump()["memory"]["cut"]["next"]["arguments"]}
    ranked = await handle_search(SearchInput.model_validate(args))
    expected = [h.memory_key for h in others[7:]]
    if hidden != "new":
        expected.append("old")
    assert [h.memory_key for h in ranked._memory_hits] == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("unavailable", [False, True])
async def test_fitting_a_reply_that_skipped_a_decision_writes_only_its_final_continuation(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    unavailable: bool,
) -> None:
    from unittest.mock import AsyncMock

    from server.core.read_envelope import ReplyBudget, bind_budget
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.api.ops_loom_search import search
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search
    from server.transport.reply_budget import CUT_NEXT_DROPPED, HTTP_MEASURE, fit_answer

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "replaced", 4)
    first, new, spare, old = world.hits_by_ns["ns"]
    others = _independent_decisions(world, spare)
    world.hits_by_ns["ns"] = [first, new, *others, old]
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=13,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
    )
    out = await handle_search(asked)
    assert len(out._memory_hits) == 13
    monkeypatch.setattr(parked, "current_budget", lambda: SimpleNamespace(chars=2000))
    more = await parked.park(
        op="search.query", auth=None, input=asked, result=out, kept=1, dropped=12
    )
    assert more
    world.heads["new"].update(version=2, tags=[HERE, SESSION])
    request = SearchInput.model_validate(more.arguments)
    page = await handle_search(request)
    payload = page.model_dump(mode="json")
    results = payload["memory"]["results"]
    assert len(results) == 7
    store = AsyncMock(wraps=search_pages.store_page)
    if unavailable:
        store.side_effect = OSError("unavailable")
    monkeypatch.setattr(search_pages, "store_page", store)
    limit = HTTP_MEASURE.whole(payload) + 1000
    with bind_budget(ReplyBudget(limit, "call")):
        fitted = await fit_answer(
            search, page, payload, input_obj=request, auth=None, measure=HTTP_MEASURE
        )
    assert fitted.payload["memory"]["results"] == results
    assert store.await_count == 1
    if unavailable:
        assert not fitted.payload["cut"].get("next")
        assert f"search.query: {CUT_NEXT_DROPPED} (OSError)" in fitted.payload["degraded"]
    else:
        assert fitted.payload["cut"]["next"]["arguments"]["page"]


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("skipped", [False, True])
@pytest.mark.parametrize("cut_again", [False, True])
async def test_a_skipped_decision_cannot_qualify_a_later_reply(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    skipped: bool,
    cut_again: bool,
) -> None:
    """A decision can come back into scope without the reader having seen it."""
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "replaced", 4)
    first, new, spare, old = world.hits_by_ns["ns"]
    others = _independent_decisions(world, spare)
    world.hits_by_ns["ns"] = [first, new, *others, old]
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=13,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
    )
    out = await handle_search(asked)
    assert len(out._memory_hits) == 13
    monkeypatch.setattr(parked, "current_budget", lambda: SimpleNamespace(chars=2000))
    more = await parked.park(
        op="search.query", auth=None, input=asked, result=out, kept=1, dropped=12
    )
    assert more
    if skipped:
        world.heads["new"].update(version=2, tags=[HERE, SESSION])
    request = SearchInput.model_validate(more.arguments)
    page = await handle_search(request)
    shown = [h.memory_key for h in page._memory_hits]
    assert ("new" in shown) is not skipped
    assert len(shown) > 3 and "old" not in shown
    kept = 3 if cut_again else len(shown)
    more = await parked.park(
        op="search.query",
        auth=None,
        input=request,
        result=page,
        kept=kept,
        dropped=len(shown) - kept,
    )
    assert more
    if skipped:
        world.heads["new"].update(version=3, tags=[HERE])
    monkeypatch.setattr(parked, "current_budget", lambda: SimpleNamespace(chars=None))
    last = await handle_search(SearchInput.model_validate(more.arguments))
    seen = shown[:kept] + [h.memory_key for h in last._memory_hits]
    expected = [h.memory_key for h in others]
    assert seen == (expected if skipped else ["new", *expected, "old"])


def _timeout_first_decision(patch: pytest.MonkeyPatch) -> None:
    from server.memory.app.search import guidance

    heads = guidance.guidance_heads

    async def unresponsive(keys: Any) -> dict[Any, Any]:
        if any(key[-1] == "first" for key in keys):
            raise TimeoutError
        return await heads(keys)

    patch.setattr(guidance, "guidance_heads", unresponsive)
    patch.setattr(guidance, "judged_heads", unresponsive)


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("path", ["together", "ranked", "cut_again"])
@pytest.mark.parametrize(
    ("state", "explain"),
    [
        ("live", False),
        ("removed", False),
        ("too_weak", False),
        ("middle_gone", False),
        ("timeout", False),
        ("timeout", True),
    ],
)
async def test_a_short_reply_can_warn_about_a_surviving_decision(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    path: str,
    state: str,
    explain: bool,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "chain", 2)
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.34)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.5)
    first, middle, _, old = world.hits_by_ns["ns"]
    score = 0.31 if state == "too_weak" else 0.41
    world.hits_by_ns["ns"] = [
        first,
        replace(middle, distance=1 - score, rank_score=score),
        replace(old, distance=0.82, rank_score=0.18),
    ]
    size = 2 if path == "ranked" else 3
    ask = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=size,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
        explain=explain,
    )
    full = await handle_search(ask)
    assert [h.memory_key for h in full._memory_hits] == ["first", "new", "old"][:size]
    cut = await parked.park(
        op="search.query", auth=None, input=ask, result=full, kept=1, dropped=size - 1
    )
    assert cut
    if state not in ("live", "timeout"):
        world.heads["first"] = {"status": "deleted"}
    next_input = SearchInput.model_validate(cut.arguments)
    with monkeypatch.context() as patch:
        if state == "timeout":
            _timeout_first_decision(patch)
        page = await handle_search(next_input)
    warning = state != "live"
    expected = [] if state == "too_weak" else [("new", warning), ("old", warning)]
    section = page.model_dump()["memory"]
    rows = [(h["memory_key"], bool(h.get("below_threshold"))) for h in section["results"]]
    assert rows == expected[: size - 1]
    if not rows or path == "together":
        return
    if path == "cut_again":
        again = await parked.park(
            op="search.query", auth=None, input=next_input, result=page, kept=1, dropped=1
        )
        assert again
        args = again.arguments
    else:
        args = section["cut"]["next"]["arguments"]
    if state == "middle_gone":
        world.heads["new"] = {"status": "deleted"}
    last = (await handle_search(SearchInput.model_validate({"org": "o", **args}))).model_dump()[
        "memory"
    ]
    assert [(h["memory_key"], bool(h.get("below_threshold"))) for h in last["results"]] == (
        [] if state == "middle_gone" else expected[1:]
    )


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize(("width", "kept"), [(2, 0), (2, 1), (3, 0), (3, 1), (3, 2)])
@pytest.mark.parametrize("explain", [False, True])
async def test_a_mixed_page_preserves_a_warning_after_recovery(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    width: int,
    kept: int,
    explain: bool,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "chain", 2)
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.34)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.5)
    first, middle, spare, old = world.hits_by_ns["ns"]
    others = [spare]
    if width == 3:
        others.append(
            replace(
                spare,
                memory_key="spare2",
                content_excerpt="also related",
                content_sha256="spare2",
                distance=0.17,
                rank_score=0.83,
            )
        )
    world.hits_by_ns["ns"] = [
        first,
        replace(middle, distance=0.59, rank_score=0.88),
        *others,
        replace(old, distance=0.82, rank_score=0.18),
    ]
    ask = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=2,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
        explain=explain,
    )
    full = await handle_search(ask)
    cut = await parked.park(op="search.query", auth=None, input=ask, result=full, kept=1, dropped=1)
    assert cut
    with monkeypatch.context() as patch:
        _timeout_first_decision(patch)
        second = await handle_search(SearchInput.model_validate(cut.arguments))
    section = second.model_dump()["memory"]
    assert [(row["memory_key"], row.get("below_threshold")) for row in section["results"]] == [
        ("new", True)
    ]
    args = section["cut"]["next"]["arguments"]
    resumed = SearchInput.model_validate({"org": "o", **args, "top_k": width})
    page = await handle_search(resumed)
    if kept:
        rest = await parked.park(
            op="search.query",
            auth=None,
            input=resumed,
            result=page,
            kept=kept,
            dropped=width - kept,
        )
        assert rest
        page = await handle_search(SearchInput.model_validate(rest.arguments))
    rows = page.model_dump()["memory"]["results"]
    expected = [(hit.memory_key, False) for hit in others[kept:]] + [("old", True)]
    assert [(h["memory_key"], bool(h.get("below_threshold"))) for h in rows] == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("hidden", ["deleted", "trimmed"])
@pytest.mark.parametrize("remove_middle", [True, False])
@pytest.mark.parametrize("last_width", [1, 2])
async def test_a_warned_middle_decision_can_still_explain_the_oldest(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    hidden: str,
    remove_middle: bool,
    last_width: int,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "chain", 2)
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.34)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.5)
    first, new, spare, old = world.hits_by_ns["ns"]
    new = replace(new, distance=0.59, rank_score=0.41)
    old = replace(old, distance=0.82, rank_score=0.18)
    trimmed = hidden == "trimmed"
    leading = [first]
    middle = [new]
    if trimmed:
        leading = [
            spare,
            replace(first, content_excerpt="Store invoices.", distance=0.39, rank_score=0.61),
        ]
        world.heads["extra"] = {}
        middle.append(
            replace(
                spare,
                memory_key="extra",
                content_excerpt="Check a receipt.",
                content_sha256="extra",
                distance=0.6,
                rank_score=0.4,
            )
        )
    world.hits_by_ns["ns"] = [*leading, *middle, old]
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=len(leading),
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
    )
    page = (await handle_search(asked)).model_dump()["memory"]
    assert [h["memory_key"] for h in page["results"]] == ["spare" if trimmed else "first"]
    if not trimmed:
        world.heads["first"] = {"status": "deleted"}
    page = (
        await handle_search(
            SearchInput.model_validate({"org": "o", **page["cut"]["next"]["arguments"]})
        )
    ).model_dump()["memory"]
    assert {h["memory_key"] for h in page["results"]} == {h.memory_key for h in middle}
    assert all(h.get("below_threshold") for h in page["results"])
    if remove_middle:
        world.heads["new"] = {"status": "deleted"}
    again = SearchInput.model_validate(
        {"org": "o", **page["cut"]["next"]["arguments"], "top_k": last_width}
    )
    last = (await handle_search(again)).model_dump()["memory"]
    assert [(h["memory_key"], bool(h.get("below_threshold"))) for h in last["results"]] == (
        [] if remove_middle else [("old", True)]
    )


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("size, removed", [(1, False), (1, True), (2, False), (3, False)])
async def test_a_warning_only_page_can_qualify_history_after_strong_hits(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    size: int,
    removed: bool,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "live", 2)
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.34)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.5)
    first, new, spare, old = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        first,
        spare,
        replace(new, distance=0.59, rank_score=0.41),
        replace(old, distance=0.82, rank_score=0.18),
    ]
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=size,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
    )
    seen: list[tuple[str, bool]] = []
    for _ in range(4):
        section = (await handle_search(asked)).model_dump()["memory"]
        seen.extend((h["memory_key"], bool(h.get("below_threshold"))) for h in section["results"])
        if not section.get("cut"):
            break
        if removed and ("new", True) in seen:
            world.heads.setdefault("new", {}).update(status="deleted")
        asked = SearchInput.model_validate({"org": "o", **section["cut"]["next"]["arguments"]})
    expected = [("first", False), ("spare", False)]
    # A mixed page drops the warned decision. Seeing another page
    # later cannot turn that omission into support for the old one.
    if size < 3:
        expected.append(("new", True))
        if not removed:
            expected.append(("old", True))
    assert seen == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("older", [0.48, 0.44, 0.4, 0.32])
@pytest.mark.parametrize("explain", [False, True])
@pytest.mark.parametrize("removed", [False, True])
async def test_ranked_pages_keep_history_and_its_warning(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    older: float,
    explain: bool,
    removed: bool,
) -> None:
    """A weak decision can pass the precision floor and explain an even weaker one."""
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "live", 2)
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.34)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.5)
    _, new, _, old = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(new, distance=0.59, rank_score=0.41),
        replace(old, distance=1 - older, rank_score=older),
    ]
    history_first = older > 0.41
    if history_first:
        world.hits_by_ns["ns"].reverse()
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=2,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
        explain=explain,
    )

    def rows(section: dict[str, Any]) -> list[tuple[str, bool]]:
        return [(h["memory_key"], bool(h.get("below_threshold"))) for h in section["results"]]

    complete = await handle_search(asked)
    # With both hits available the answer can lead with a current
    # fact within 0.03. A one-row page has only the ranked hit.
    expected = [("new", True), ("old", True)]
    assert sorted(rows(complete.model_dump()["memory"])) == expected
    if history_first:
        expected.reverse()
    first = await handle_search(asked.model_copy(update={"top_k": 1}))
    memory = first.model_dump()["memory"]
    assert rows(memory) == expected[:1]
    if removed:
        world.heads.setdefault("new", {}).update(status="deleted")
        if history_first or (not explain and older < 0.34):
            expected.pop()
    next_args = memory["cut"]["next"]["arguments"]
    second = await handle_search(SearchInput.model_validate({"org": "o", **next_args}))
    assert rows(memory) + rows(second.model_dump()["memory"]) == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("kept", [0, 1])
@pytest.mark.parametrize("explain, warned", [(True, False), (True, True), (False, True)])
@pytest.mark.parametrize("removed", ["", "old", "new"])
async def test_a_short_reply_keeps_independent_history_and_its_warning(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    kept: int,
    explain: bool,
    warned: bool,
    removed: str,
) -> None:
    """A predecessor can qualify on its own, even with no successor in the reply."""
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "live", 2)
    first, new, _, old = world.hits_by_ns["ns"]
    if warned:
        monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.34)
        monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.5)
        first = replace(new, distance=0.59, rank_score=0.41)
    world.hits_by_ns["ns"] = [first, replace(old, distance=0.6, rank_score=0.4)]
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=2,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
        explain=explain,
    )
    out = await handle_search(asked)
    keys = ["new" if warned else "first", "old"]
    assert [h.memory_key for h in out._memory_hits] == keys
    assert [bool(h.get("below_threshold")) for h in out.model_dump()["memory"]["results"]] == [
        warned
    ] * 2
    cut = await parked.park(
        op="search.query", auth=None, input=asked, result=out, kept=kept, dropped=2 - kept
    )
    assert cut
    if removed:
        world.heads.setdefault(removed, {}).update(status="deleted")
    again = await handle_search(SearchInput.model_validate({**cut.arguments, "query": "next"}))
    expected = [k for k in keys[kept:] if k != removed]
    assert [h.memory_key for h in again._memory_hits] == expected
    assert [bool(h.get("below_threshold")) for h in again.model_dump()["memory"]["results"]] == [
        warned
    ] * len(expected)


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("kept", [0, 1, 2, 3])
@pytest.mark.parametrize(
    "state", ["live", "edited", "deleted", "scoped", "include_scoped", "stale"]
)
async def test_a_short_reply_checks_history_even_when_the_answer_fitted(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    state: str,
    kept: int,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "replaced", 4)
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=4,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
        include_scoped=state == "include_scoped",
    )
    out = await handle_search(asked)
    ordered = ["first", "new", "spare", "old"]
    assert [h.memory_key for h in out._memory_hits] == ordered
    cut = await parked.park(
        op="search.query", auth=None, input=asked, result=out, kept=kept, dropped=4 - kept
    )
    assert cut
    if state == "edited":
        world.heads["new"].update(version=2, content_sha256="b" * 64)
    elif state == "deleted":
        world.heads["new"].update(status="deleted")
    elif state in {"scoped", "include_scoped"}:
        world.heads["new"].update(version=2, tags=[HERE, SESSION])
    elif state == "stale":
        _stale_key(monkeypatch, "new")
    again = await handle_search(SearchInput.model_validate({**cut.arguments, "query": "next"}))
    expected = ordered[kept:]
    if state not in {"live", "include_scoped"}:
        expected = [key for key in expected if key not in {"new", "old"}]
    assert [h.memory_key for h in again._memory_hits] == expected
    if "old" in expected:
        assert all(not h.get("below_threshold") for h in again.model_dump()["memory"]["results"])


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("ranked", [False, True])
@pytest.mark.parametrize(
    "edit", ["active", "conflicted", "deleted", "strong", "code", "other_repo", "proposed"]
)
async def test_a_previous_answer_must_still_qualify_by_name_or_score(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    ranked: bool,
    edit: str,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    key = "accounts/review"
    size = 1 if ranked else 4
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "replaced", size)
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", -1)
    hits = world.hits_by_ns["ns"]
    strong = edit == "strong"
    hits[1] = replace(
        hits[1],
        memory_key=key,
        distance=0.1 if strong else 0.9,
        rank_score=0.9 if strong else 0.11,
    )
    world.heads[key] = world.heads.pop("new")
    decision_versions["old"] = key
    asked = SearchInput(
        org="o",
        namespace="ns",
        query=key,
        top_k=size,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
    )
    out = await handle_search(asked)
    assert [h.memory_key for h in out._memory_hits] == [key, "first", "spare", "old"][:size]
    if ranked:
        arguments = out.model_dump()["memory"]["cut"]["next"]["arguments"]
    else:
        cut = await parked.park(
            op="search.query", auth=None, input=asked, result=out, kept=1, dropped=3
        )
        assert cut
        arguments = cut.arguments
    if edit == "code":
        from server.memory.app.search import guidance

        async def changed(org: str, rows: list[dict[str, Any]]) -> list[str]:
            return ["changed" if row.get("content_sha256") == "a" * 64 else "fresh" for row in rows]

        monkeypatch.setattr(guidance, "guidance_code_states", changed)
    elif edit in ("other_repo", "proposed"):
        world.heads[key].update(
            version=2, tags=[ELSEWHERE] if edit == "other_repo" else [HERE, UNDECIDED]
        )
    else:
        world.heads[key].update(version=2, status="conflicted" if strong else edit)
    shown = []
    for _ in range(4):
        page = await handle_search(
            SearchInput.model_validate({"org": "o", **arguments, "query": "next"})
        )
        shown.extend(h.memory_key for h in page._memory_hits)
        section = page.model_dump().get("memory") or {}
        if not section.get("cut"):
            break
        arguments = section["cut"]["next"]["arguments"]
    expected = ["first", "spare"]
    if edit in ("active", "strong"):
        expected.append("old")
    assert shown == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("ranked", [False, True])
@pytest.mark.parametrize("merged_hour", [None, 11, 12, 13])
async def test_a_branch_merge_ends_the_support_of_an_earlier_answer(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    ranked: bool,
    merged_hour: int | None,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app import scope_ended
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    merged = None

    async def merge_time(org: str, namespace: str, repo: str, branch: str) -> datetime | None:
        return merged

    monkeypatch.setattr(scope_ended, "branch_merged_at", merge_time)
    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    set_request_branch("feature")
    size = 2 if ranked else 4
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "replaced", size)
    hits = world.hits_by_ns["ns"]
    hits[1] = replace(
        hits[1], tags=[HERE, "scope:branch", "branch:feature"], created_at="2026-12-02 12:00:00"
    )
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=size,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
    )
    out = await handle_search(asked)
    assert [h.memory_key for h in out._memory_hits] == ["first", "new", "spare", "old"][:size]
    if ranked:
        assert out.memory is not None
        arguments = out.model_dump()["memory"]["cut"]["next"]["arguments"]
    else:
        cut = await parked.park(
            op="search.query", auth=None, input=asked, result=out, kept=2, dropped=2
        )
        assert cut
        arguments = cut.arguments

    if merged_hour is not None:
        merged = datetime(2026, 12, 2, merged_hour)
    page = await handle_search(
        SearchInput.model_validate({"org": "o", **arguments, "query": "next"})
    )
    expected = ["spare"] if merged_hour is not None and merged_hour >= 12 else ["spare", "old"]
    assert [h.memory_key for h in page._memory_hits] == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("ranked", [False, True])
@pytest.mark.parametrize("state", ["live", "deleted", "scoped", "include_scoped", "edited"])
async def test_history_on_a_shortened_second_page_still_needs_its_original_answer(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    ranked: bool,
    state: str,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    size = 2 if ranked else 4
    _hold_decisions_for_paging(world, monkeypatch, decision_versions, "replaced", size)
    asked = SearchInput(
        org="o",
        namespace="ns",
        query="AccountSweep",
        top_k=size,
        sections=["memory"],
        namespace_scope="this",
        include_superseded=True,
        include_scoped=state == "include_scoped",
    )
    out = await handle_search(asked)
    assert [h.memory_key for h in out._memory_hits] == ["first", "new", "spare", "old"][:size]
    if ranked:
        assert out.memory is not None
        arguments = out.model_dump()["memory"]["cut"]["next"]["arguments"]
    else:
        first = await parked.park(
            op="search.query", auth=None, input=asked, result=out, kept=2, dropped=2
        )
        assert first
        arguments = first.arguments
    page = SearchInput.model_validate({"org": "o", **arguments, "query": "next"})
    more = await handle_search(page)
    assert [h.memory_key for h in more._memory_hits] == ["spare", "old"]
    if ranked:
        assert more._memory_history
        assert not any("content_excerpt" in row for row in more._memory_history)
    last = await parked.park(
        op="search.query", auth=None, input=page, result=more, kept=1, dropped=1
    )
    assert last
    if state == "deleted":
        world.heads["new"].update(status="deleted")
    elif state == "edited":
        world.heads["new"].update(version=2, content_sha256="b" * 64)
    elif state in {"scoped", "include_scoped"}:
        world.heads["new"].update(version=2, tags=[HERE, SESSION])
    again = await handle_search(SearchInput.model_validate({**last.arguments, "query": "next"}))
    expected = ["old"] if state in {"live", "include_scoped"} else []
    assert [h.memory_key for h in again._memory_hits] == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("state", ["live", "deleted", "edited", "stale", "chain"])
async def test_a_refill_cannot_vouch_for_a_skipped_successor(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    decision_versions: dict[str, str],
    state: str,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from tests.unit._search_plan import plan_of

    _hold_decisions_for_paging(world, monkeypatch, decision_versions, state, 1)
    page = ""
    shown: list[str] = []
    for _ in range(4):
        plan = plan_of(
            SearchInput(
                org="o",
                namespace="ns",
                query="AccountSweep",
                top_k=1,
                include_superseded=True,
                page=page,
            )
        )
        out = await handle_memory_search(fanout._memory_input(plan))
        served = fanout._served_memory(plan, fanout._searched("memory", out))
        payload = {"memory": served.section}
        fanout.answer_first(
            payload, "ns", named=served.named, moved=served.moved, earlier=served.earlier
        )
        shown.extend(row["memory_key"] for row in payload["memory"]["results"])
        if not page:
            assert shown == ["first"]
            if state in ("deleted", "chain"):
                world.heads["new"] = {"status": "deleted"}
            elif state == "edited":
                world.heads["new"] = {"version": 2, "content_sha256": "changed"}
            elif state == "stale":
                _stale_key(monkeypatch, "new")
        elif _keys(out) == ["spare"] and state != "live":
            assert out.stale_dropped == 1
        if not out.next_page:
            break
        page = out.next_page
    assert shown == (["first", "new", "spare", "old"] if state == "live" else ["first", "spare"])


@pytest.mark.parametrize("first_size", [1, 2])
@pytest.mark.parametrize("missing", ["none", "answer", "link", "other_user", "unseen"])
def test_a_page_follows_only_visible_links_back_to_a_qualifying_answer(
    first_size: int, missing: str
) -> None:
    from server.memory.app.search.output import _earlier_successors

    new = {"namespace": "ns", "memory_key": "new", "row_identity": ["a", "author", "s"]}
    middle = {**new, "memory_key": "middle", "superseded_by": "new"}
    if missing == "other_user":
        middle["row_identity"] = ["a", "another", "s"]
    rows = [new, middle]
    payload = {
        "first_page_scope": rows[:first_size],
        "hits": rows[first_size:],
        "answer_positions": [0] if missing != "unseen" else [],
    }
    denied = {"answer": {0}, "link": {1}}.get(missing, set())
    prior = _earlier_successors(payload, 2 - first_size, {"ns"}, denied)
    assert any(row["memory_key"] == "middle" for row in prior) is (missing == "none")


@pytest.mark.parametrize("first_page", [True, False])
@pytest.mark.parametrize("allowed", ["same", "label", "namespace", "different_user", "not_yet"])
def test_a_page_only_counts_earlier_answers_the_reader_can_see(
    first_page: bool,
    allowed: str,
) -> None:
    from server.memory.app.search.output import _earlier_successors

    successor = {"namespace": "ns", "memory_key": "new", "row_identity": ["a", "author", "s"]}
    previous = [successor] if first_page else []
    payload = {
        "first_page_scope": previous,
        "hits": [] if first_page else [successor],
        "answer_positions": [0],
    }
    earlier = _earlier_successors(
        payload,
        0 if first_page or allowed == "not_yet" else 1,
        set() if allowed == "namespace" else {"ns"},
        {0} if allowed == "label" else set(),
    )
    old = {
        "namespace": "ns",
        "memory_key": "old",
        "status": "superseded",
        "user_id": "reader" if allowed == "different_user" else "author",
        "superseded_by": "new",
        "similarity": 0.1,
        "below_threshold": True,
    }
    lead = {"namespace": "ns", "memory_key": "other", "source": "fact", "similarity": 0.95}
    section = fanout.drop_flagged_hits({"results": [lead, old]}, beside=earlier)
    fanout.answer_first({"memory": section}, "ns", earlier=earlier)
    expected = allowed == "same" or (first_page and allowed == "not_yet")
    assert (old in section["results"]) is expected
    assert ("below_threshold" not in old) is expected


@pytest.mark.usefixtures("pages", "decision_versions")
@pytest.mark.parametrize("chosen", [True, False])
@pytest.mark.parametrize("size", [2, 3])
async def test_a_replaced_answer_survives_the_page_boundary_at_the_default_floor(
    world: SimpleNamespace, chosen: bool, size: int
) -> None:
    first, new, old = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(first, status="active", memory_type="decision"),
        replace(new, status="active", memory_type="decision"),
        replace(old, status="superseded", memory_type="decision", distance=0.90, rank_score=0.10),
    ]
    out = await handler.handle_memory_search_op(
        _asked(
            top_k=size,
            paging=True,
            include_superseded=True,
            floor_mode="drop",
            min_similarity=0.25 if chosen else None,
        )
    )
    keys = _keys(out)
    if out.next_page:
        more = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=size))
        assert not more.next_page
        keys.extend(_keys(more))
    assert keys == (["first", "new"] if chosen else ["first", "new", "old"])


def _session_hit(fact: SearchHit, source: str, session: str, score: float) -> SearchHit:
    key = f"chunk:{session}:0" if source == "chunk" else f"summary:{session}"
    return replace(
        fact,
        source=source,
        identity=None,
        memory_key=key,
        distance=1 - score,
        rank_score=score,
        content_excerpt=f"Current account records are in {session}.",
    )


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("source", ["chunk", "summary"])
@pytest.mark.parametrize("paging", [False, True])
@pytest.mark.parametrize("size", [1, 2])
@pytest.mark.parametrize("postgres", [False, True])
async def test_a_lost_name_leaves_its_place_to_conversation_evidence(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    paging: bool,
    size: int,
    postgres: bool,
) -> None:
    key = "accounts/review"
    _hold(world, **{key: (HERE,)})
    (fact,) = world.hits_by_ns["ns"]
    hit = _session_hit(fact, source, "session", 0.91)
    world.hits_by_ns["ns"] = [
        hit,
        replace(fact, status="active", content_sha256="a" * 64, distance=0.38, rank_score=0.62),
    ]
    if postgres:
        _stale_key(monkeypatch, key)
    world.heads[key] = {"version": 2, "content_sha256": "b" * 64}
    out = await handler.handle_memory_search_op(
        _asked(
            query=key, top_k=size, paging=paging, key_match_mode="always", retrieval_budget="deep"
        )
    )
    assert _keys(out) == [hit.memory_key]
    assert out.results[0].session_id == "session"
    assert not out.next_page


@pytest.mark.parametrize("with_fact", [False, True])
def test_a_chunk_can_fill_a_place_only_when_no_more_facts_fit(with_fact: bool) -> None:
    from server.memory.app.search.knobs import fill_places
    from tests.unit._search_pages_fakes import search_hit

    kept = search_hit("chunk:a:1", 0.95, session="a")
    second = search_hit("chunk:b:1", 0.9, session="b")
    third = search_hit("chunk:c:1", 0.85, session="c")
    fourth = search_hit("chunk:d:1", 0.8, session="d")
    guide = search_hit("guide", 0.7, session="b")
    ranked = [second, third, fourth]
    if with_fact:
        ranked.append(guide)
    added = fill_places(
        _asked(top_k=3, chunk_cap_share=0.5), [kept], ranked, 2, session_cap=1, per_key_cap=1
    )
    assert added == ([third, guide] if with_fact else [second, third])


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize(
    ("source", "limit"), [("chunk", {"chunk_cap_share": 0.5}), ("summary", {"summary_cap": 1})]
)
@pytest.mark.parametrize("postgres", [False, True])
@pytest.mark.parametrize("shared", ["neither", "session", "excerpt"])
async def test_a_lost_name_still_honours_the_conversation_limit(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    limit: dict[str, float],
    postgres: bool,
    shared: str,
) -> None:
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE,)})
    fact, guide = world.hits_by_ns["ns"]
    first = _session_hit(fact, source, "first", 0.91)
    second = _session_hit(fact, source, "second", 0.89)
    if shared == "session":
        guide = replace(guide, session_id="second", identity=("a", "-", "second"))
    elif shared == "excerpt":
        guide = replace(guide, content_excerpt=second.content_excerpt)
    world.hits_by_ns["ns"] = [
        first,
        second,
        replace(fact, status="active", content_sha256="a" * 64, distance=0.38, rank_score=0.62),
        replace(guide, status="active", distance=0.58, rank_score=0.42),
    ]
    if postgres:
        _stale_key(monkeypatch, key)
    world.heads[key] = {"version": 2, "content_sha256": "b" * 64}
    out = await handler.handle_memory_search_op(
        _asked(
            query=key,
            top_k=2,
            paging=True,
            diversify="session",
            diversify_session_cap=1,
            key_match_mode="always",
            retrieval_budget="deep",
            **limit,
        )
    )
    assert _keys(out) == [first.memory_key, "guide"]
    assert out.next_page
    after = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=2))
    assert _keys(after) == [second.memory_key]
    assert not after.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("paging", [True, False])
@pytest.mark.parametrize("postgres", [True, False])
@pytest.mark.parametrize("tagged", [True, False])
@pytest.mark.parametrize("places", [0, 3])
async def test_a_rejected_name_leaves_the_only_demoted_guide_available(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    paging: bool,
    postgres: bool,
    tagged: bool,
    places: int,
) -> None:
    monkeypatch.setattr(settings, "memory_search_code_changed_places", places)
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE, "noise") if tagged else (HERE,)})
    named, guide = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, status="active", content_sha256="d" * 64, distance=0.03, rank_score=0.97),
        replace(named, status="active", content_sha256="a" * 64, distance=0.38, rank_score=0.62),
    ]
    if postgres:
        _stale_key(monkeypatch, key)
    world.heads.update(
        {
            key: {"version": 2, "content_sha256": "b" * 64},
            "guide": {"tags": [HERE, "noise"], "version": 2, "content_sha256": "d" * 64},
        }
    )
    out = await handler.handle_memory_search_op(
        _asked(
            query=key,
            paging=paging,
            top_k=1,
            key_match_mode="always",
            retrieval_budget="deep",
            demote_tags=["noise"],
        )
    )
    assert _keys(out) == ["guide"]
    assert not out.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("postgres", [True, False])
@pytest.mark.parametrize("constraint", ["speaker", "repeat", "both"])
@pytest.mark.parametrize("paging", [True, False])
async def test_a_rejected_name_leaves_room_for_a_distinct_voice_or_excerpt(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    constraint: str,
    paging: bool,
) -> None:
    key = "accounts/review"
    _hold(
        world,
        **{key: (HERE,), "guide": (HERE,), "second": (HERE,), "third": (HERE,), "other": (HERE,)},
    )
    named, guide, second, third, other = world.hits_by_ns["ns"]
    if constraint != "speaker":
        second, third = (
            replace(row, content_excerpt=guide.content_excerpt) for row in (second, third)
        )
    ranked = [
        replace(guide, speaker="one"),
        replace(second, speaker="one"),
        replace(third, speaker="one"),
        replace(other, speaker="two"),
        replace(named, speaker="two", content_sha256="a" * 64, distance=0.38, rank_score=0.62),
    ]
    world.hits_by_ns["ns"] = [replace(hit, status="active") for hit in ranked]
    if postgres:
        _stale_key(monkeypatch, key)
    world.heads[key] = {"version": 2, "content_sha256": "b" * 64}
    out = await handler.handle_memory_search_op(
        _asked(
            query=key,
            paging=paging,
            top_k=2,
            key_match_mode="always",
            retrieval_budget="deep",
            per_speaker_quota=0 if constraint == "repeat" else 1,
        )
    )
    assert _keys(out) == ["guide", "other"]
    if paging:
        assert out.next_page
        after = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=2))
        assert set(_keys(after)) == {"second", "third"}
        assert not after.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("postgres", [True, False])
@pytest.mark.parametrize("mode", ["readmit", "ids_only", "drop"])
@pytest.mark.parametrize("paging", [True, False])
@pytest.mark.parametrize("size", [1, 2])
async def test_a_rejected_name_keeps_distinct_weak_matches_in_rank_order(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    mode: str,
    paging: bool,
    size: int,
) -> None:
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE,), "another": (HERE,)})
    named, guide, other = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(named, status="active", content_sha256="a" * 64),
        replace(guide, status="active", distance=0.61, rank_score=0.39, content_sha256="c" * 64),
        replace(other, status="active", distance=0.65, rank_score=0.35, content_sha256="d" * 64),
    ]
    if postgres:
        _stale_key(monkeypatch, key)
    world.heads[key] = {"version": 2, "content_sha256": "b" * 64}
    world.heads["guide"] = {"content_sha256": "c" * 64}
    world.heads["another"] = {"content_sha256": "d" * 64}
    out = await handler.handle_memory_search_op(
        _asked(
            query=key,
            paging=paging,
            top_k=size,
            key_match_mode="always",
            retrieval_budget="deep",
            min_similarity=0.5,
            floor_mode=mode,
        )
    )
    expected = [] if mode == "drop" else ["guide", "another"]
    assert _keys(out) == expected[:size]
    results = list(out.results)
    if paging and len(expected) > size:
        assert out.next_page
        out = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=size))
        assert _keys(out) == expected[size:]
        results.extend(out.results)
    for hit in results:
        assert bool(hit.content_excerpt) == (mode == "readmit")
        assert hit.score_components.get("below_floor")
    assert not out.next_page


@pytest.mark.parametrize("postgres", [True, False])
@pytest.mark.parametrize("source", ["chunk", "summary"])
async def test_a_rejected_name_leaves_the_session_slot_for_a_distinct_hit(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, postgres: bool, source: str
) -> None:
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE,)})
    named, guide = world.hits_by_ns["ns"]
    repeated = _session_hit(guide, source, "second", 0.87)
    distinct = _session_hit(guide, source, "second", 0.82)
    # The guide outranks both excerpts after summary calibration.
    world.hits_by_ns["ns"] = [
        replace(named, status="active", content_sha256="a" * 64, distance=0.3, rank_score=0.7),
        replace(guide, status="active"),
        replace(
            repeated,
            content_excerpt=guide.content_excerpt,
            memory_key="chunk:second:1" if source == "chunk" else "summary:first",
        ),
        distinct,
    ]
    if postgres:
        _stale_key(monkeypatch, key)
    world.heads[key] = {"version": 2, "content_sha256": "b" * 64}
    out = await handler.handle_memory_search_op(
        _asked(
            query=key,
            top_k=2,
            key_match_mode="always",
            retrieval_budget="deep",
            diversify="session",
            diversify_session_cap=1,
            summary_cap=1,
        )
    )
    assert _keys(out) == ["guide", distinct.memory_key]


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("postgres", [True, False])
@pytest.mark.parametrize("tagged", [True, False])
async def test_a_rejected_name_leaves_equally_demoted_results_in_rank_order(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, postgres: bool, tagged: bool
) -> None:
    key = "accounts/review"
    tags = (HERE, "noise") if tagged else (HERE,)
    _hold(world, **{key: (HERE,), "guide": tags, "notes": tags})
    named, guide, notes = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, status="active", distance=0.07, rank_score=0.93),
        replace(notes, status="active", distance=0.27, rank_score=0.73),
        replace(named, status="active", content_sha256="a" * 64, distance=0.38, rank_score=0.62),
    ]
    if postgres:
        _stale_key(monkeypatch, key)
    world.heads[key] = {"version": 2, "content_sha256": "b" * 64}
    for name in ("guide", "notes"):
        world.heads[name] = {"tags": [HERE, "noise"]}
    out = await handler.handle_memory_search_op(
        _asked(
            query=key,
            paging=True,
            top_k=1,
            key_match_mode="always",
            retrieval_budget="deep",
            demote_tags=["noise"],
        )
    )
    assert _keys(out) == ["guide"]
    assert out.next_page
    after = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=1))
    assert _keys(after) == ["notes"]
    assert not after.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("source", ["fact", "chunk", "summary"])
@pytest.mark.parametrize("places", [0, 3])
@pytest.mark.parametrize("postgres", [False, True])
async def test_a_rejected_name_leaves_clean_evidence_ahead_of_a_demoted_guide(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    places: int,
    postgres: bool,
) -> None:
    monkeypatch.setattr(settings, "memory_search_code_changed_places", places)
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE,), "clean": (HERE,)})
    named, guide, clean = world.hits_by_ns["ns"]
    if source != "fact":
        clean = _session_hit(clean, source, "second", 0.75)
    world.hits_by_ns["ns"] = [
        replace(guide, status="active", content_sha256="d" * 64, distance=0.03, rank_score=0.97),
        replace(clean, status="active", distance=0.25, rank_score=0.75),
        replace(named, status="active", content_sha256="a" * 64, distance=0.38, rank_score=0.62),
    ]
    if postgres:
        _stale_key(monkeypatch, key)
    world.heads.update(
        {
            key: {"version": 2, "content_sha256": "b" * 64},
            "guide": {"tags": [HERE, "noise"], "version": 2, "content_sha256": "d" * 64},
        }
    )
    out = await handler.handle_memory_search_op(
        _asked(
            query=key,
            paging=True,
            top_k=1,
            key_match_mode="always",
            retrieval_budget="deep",
            demote_tags=["noise"],
        )
    )
    assert _keys(out) == [clean.memory_key]
    assert out.next_page
    after = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=1))
    assert _keys(after) == ["guide"]
    assert not after.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("explicit", [False, True])
async def test_a_stale_name_leaves_room_for_a_result_the_unified_answer_can_serve(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    from server.memory.app.loom_search.answer_first import precision_floor

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.5 if explicit else -1.0)
    floor = precision_floor()
    key = "accounts/review"
    _hold(world, **{"weak": (HERE,), "guide": (HERE,), key: (HERE,)})
    weak, guide, named = world.hits_by_ns["ns"]
    # The first substitute survives memory search but falls below the unified floor.
    world.hits_by_ns["ns"] = [
        replace(
            weak,
            status="active",
            content_excerpt="Read the invoice details.",
            distance=1.0 - (floor - 0.01),
            rank_score=floor + 0.05,
        ),
        replace(
            guide,
            status="active",
            content_excerpt="Review the vendor list.",
            distance=1.0 - (floor + 0.01),
            rank_score=floor + 0.03,
        ),
        replace(
            named,
            status="active",
            content_excerpt="Check the payment terms.",
            distance=0.48,
            rank_score=0.3,
        ),
    ]
    seen = _stale_key(monkeypatch, key)
    plan = await search_plan(org="o", namespace="ns", query=key, top_k=1)
    out = await handle_memory_search(fanout._memory_input(plan))
    served = fanout._served_memory(plan, fanout._searched("memory", out))
    payload = {"memory": served.section}
    fanout.answer_first(payload, "ns", named=served.named, moved=served.moved)
    assert seen == [key]
    assert [h["memory_key"] for h in payload["memory"]["results"]] == ["guide"]
    assert not out.next_page


def _support_for_guide(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.search import evidence_support

    async def support(sql: str, params: dict[str, Any]) -> list[dict[str, int]]:
        # Each memory the hits name, its namespace first and its key last.
        return [{"n": 4 if ["ns", "a", "-", "-", "guide"] in params["names"] else 0}]

    monkeypatch.setattr(evidence_support, "get_client", lambda: SimpleNamespace(query_all=support))


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("size", [1, 2])
@pytest.mark.parametrize("paging", [False, True])
@pytest.mark.parametrize("refusal", ["floor", "tag", "digest", "body"])
async def test_a_stale_name_under_postgres_still_needs_an_eligible_replacement(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, paging: bool, refusal: str, size: int
) -> None:
    _support_for_guide(monkeypatch)
    key = "accounts/review"
    _hold(world, **{"prior": (HERE,), "weak": (HERE,), "guide": (HERE,), key: (HERE,)})
    prior, weak, guide, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(
            weak,
            distance=0.89 if refusal == "floor" else 0.1,
            status="active",
            content_excerpt="Too short" if refusal == "body" else "Read the invoice details.",
        ),
        replace(guide, distance=0.16, status="active", content_excerpt="Review the vendor list."),
        replace(named, distance=0.32, status="active", content_excerpt="Check the payment terms."),
    ]
    if size == 2:
        world.hits_by_ns["ns"].insert(
            0, replace(prior, distance=0.74, rank_score=0.94, status="active")
        )
        world.heads["prior"] = {"tags": [HERE, "old"]}
    if refusal == "tag":
        world.heads["weak"] = {"tags": [HERE, "noise"]}
    if refusal == "digest":
        world.heads["weak"] = {"version": 2, "content_sha256": "changed"}
    seen = _stale_key(monkeypatch, key)
    asked = _asked(
        query=key,
        top_k=size,
        paging=paging,
        min_similarity=0.2,
        floor_mode="drop",
        min_body_chars=15,
        exclude_tags=["noise"],
        demote_tags=["old"],
        key_match_mode="always",
        retrieval_budget="deep",
    )
    out = await handler.handle_memory_search_op(asked)
    assert seen == [key, "prior"][:size]
    assert _keys(out) == ["guide", "prior"][:size]
    assert not out.next_page
    assert not out.abstain
    assert "top_similarity=0.84" in out.calibration_explanation
    assert "evidence_support=4" in out.calibration_explanation


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("remaining", [0, 1])
async def test_the_next_page_only_counts_rows_that_pass_the_snapshot(
    world: SimpleNamespace, remaining: int
) -> None:
    rows = {"lead": (HERE,), "edited": (HERE,)}
    if remaining:
        rows["guide"] = (HERE,)
    _hold(world, **rows)
    world.heads["edited"] = {"tags": [HERE, "noise"]}
    out = await handler.handle_memory_search_op(
        _asked(top_k=1, paging=True, exclude_tags=["noise"])
    )
    assert _keys(out) == ["lead"]
    assert bool(out.next_page) == bool(remaining)
    assert out.retrieval_work["page_tail_rows"] == remaining
    if out.next_page:
        page = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=1))
        assert _keys(page) == ["guide"]
        assert not page.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("places", [0, 1, 3])
@pytest.mark.parametrize("alternative", ["same_session", "elsewhere", "past_rejections"])
@pytest.mark.parametrize("rejected", [False, True])
async def test_only_surviving_matches_count_against_the_first_page(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    places: int,
    alternative: str,
    rejected: bool,
) -> None:
    monkeypatch.setattr(settings, "memory_search_code_changed_places", places)
    key = "accounts/review"
    old = [f"expired{i}" for i in range(3)] if alternative == "past_rejections" else []
    tags = (ELSEWHERE,) if alternative == "elsewhere" else (HERE,)
    _hold(world, **{**dict.fromkeys(old, (HERE,)), "guide": tags, key: (HERE,)})
    world.hits_by_ns["ns"] = [
        replace(
            hit,
            status="active",
            content_excerpt=body,
            distance=1.0 - score,
            rank_score=score,
            identity=("a", "-", "work"),
            session_id="work",
        )
        for hit, (body, score) in zip(
            world.hits_by_ns["ns"],
            [
                *((f"Send the notice to region {i}.", 0.95 - i / 100) for i in range(len(old))),
                ("Tell the payments team about the overdue renewal.", 0.85),
                ("Inspect the dashboard for a delayed charge.", 0.62),
            ],
            strict=True,
        )
    ]
    world.heads = {
        k: {"version": 2, "status": "rejected"} for k in [*old, *([key] if rejected else [])]
    }
    cap: dict[str, Any] = (
        {"diversify": "session", "diversify_session_cap": 1}
        if alternative == "same_session"
        else {}
    )
    asked = _asked(
        query=key, top_k=1, paging=True, key_match_mode="always", retrieval_budget="deep", **cap
    )
    out = await handler.handle_memory_search_op(asked)
    assert _keys(out) == (["guide"] if rejected else [key])
    assert not out.abstain
    if rejected:
        assert not out.next_page
    else:
        assert out.next_page
        rest = await handler.handle_memory_search_op(
            asked.model_copy(update={"page": out.next_page})
        )
        assert _keys(rest) == ["guide"]
        assert not rest.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("count", [2, 5])
@pytest.mark.parametrize("bodies", ["none", "excerpt"])
async def test_a_verified_match_keeps_the_warning_and_answer_on_later_pages(
    world: SimpleNamespace,
    count: int,
    bodies: str,
) -> None:
    query = "AccountSweep"
    words = ["invoice", "receipt", "payment", "report", "order"][:count]
    _hold(world, **{w: (HERE,) for w in words})
    world.hits_by_ns["ns"] = [
        replace(
            row,
            status="active",
            verified=True,
            content_excerpt=f"Check AccountSweep in the {word} records.",
            distance=0.32 if i == 0 else 0.88,
            rank_score=0.68 if i == 0 else 0.12,
        )
        for i, (row, word) in enumerate(zip(world.hits_by_ns["ns"], words, strict=True))
    ]

    async def walk(k: int) -> tuple[list[str], list[str]]:
        page = ""
        seen = []
        offered = []
        for _ in range(count):
            plan = await search_plan(
                org="o", namespace="ns", query=query, top_k=k, page=page, bodies=bodies
            )
            out = await handle_memory_search(fanout._memory_input(plan))
            answer = fanout._served_memory(plan, fanout._searched("memory", out))
            payload = {"memory": answer.section}
            fanout.answer_first(payload, "ns", named=answer.named, moved=answer.moved)
            for h in out.results:
                if h.memory_key != words[0]:
                    assert h.below_threshold is True, h.memory_key
                seen.append(h.memory_key)
            offered.extend(h["memory_key"] for h in payload["memory"]["results"])
            if not out.next_page:
                break
            page = out.next_page
        return seen, offered

    seen, offered = await walk(count)
    assert sorted(seen) == sorted(words) and seen == offered
    assert await walk(1) == (seen, offered)


@pytest.mark.parametrize("on_page", [False, True])
@pytest.mark.parametrize(
    ("floor", "similarity", "warned", "kept"),
    [
        (0.38, 0.60, False, True),
        (0.38, 0.40, False, False),
        (0.38, 0.36, False, False),
        (0.38, 0.60, True, False),
        (0.00, 0.12, True, True),
    ],
)
async def test_a_named_team_answer_that_clears_the_floor_keeps_its_evidence(
    monkeypatch: pytest.MonkeyPatch,
    on_page: bool,
    floor: float,
    similarity: float,
    warned: bool,
    kept: bool,
) -> None:
    from tests.unit._search_pages_fakes import search_hit

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", floor)
    monkeypatch.setattr(settings, "mcp_loom_search_foreign_margin", 0.03)
    key = "accounts/review"
    plan = await search_plan(org="o", namespace="ns", query=key, top_k=2)
    fact = search_hit(key, similarity, "team")
    fact.status = "active"
    fact.score_components["named_match"] = 1
    fact.below_threshold = warned
    guide = search_hit("guide", 0.80)
    guide.status = "active"
    answer = MemorySearchOutput(
        results=[fact, guide],
        candidates_total=2,
        namespaces_searched=["ns", "team"],
        embedding_model="m",
    )
    if on_page:
        answer._page_query = key
    else:
        answer._settled_input = fanout._memory_input(plan)
    served = fanout._served_memory(plan, fanout._searched("memory", answer))
    payload: dict[str, Any] = {
        "memory": served.section,
        "knowledge": {"results": [{"namespace": "team"}]},
        "conversations": {"results": [{"msg_id": str(i)} for i in range(5)]},
    }
    fanout.answer_first(payload, "ns", named=served.named, moved=served.moved)
    keys = [hit["memory_key"] for hit in payload["memory"]["results"]]
    assert keys == ([key, "guide"] if kept else ["guide"])
    assert bool(payload["knowledge"]["results"]) is kept
    assert (len(payload["conversations"]["results"]) == 5) is kept


async def _leading_answer(query: str, k: int) -> str:
    plan = await search_plan(org="o", namespace="ns", query=query, top_k=k)
    out = await handle_memory_search(fanout._memory_input(plan))
    served = fanout._served_memory(plan, fanout._searched("memory", out))
    payload = {"memory": served.section}
    fanout.answer_first(payload, "ns", named=served.named, moved=served.moved)
    return str(payload["memory"]["results"][0]["memory_key"])


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("similarity", [0.18, 0.68])
@pytest.mark.parametrize("wording", ["distinct", "same"])
async def test_a_verified_alert_from_this_repository_can_answer_from_the_tail(
    world: SimpleNamespace, similarity: float, wording: str
) -> None:
    _hold(world, old=(ELSEWHERE,), local=(HERE,))
    old, local = world.hits_by_ns["ns"]
    text = "When AccountSweep fires, check the reconciliation report first."
    earlier = "AccountSweep used to run before the payment batch in the morning."
    world.hits_by_ns["ns"] = [
        replace(
            old,
            status="active",
            verified=True,
            distance=1.0 - similarity,
            rank_score=similarity,
            content_excerpt=text if wording == "same" else earlier,
        ),
        replace(
            local,
            status="active",
            verified=True,
            distance=0.88,
            rank_score=0.12,
            content_excerpt=text,
        ),
    ]
    for k in (1, 2):
        plan = await search_plan(org="o", namespace="ns", query="AccountSweep", top_k=k)
        out = await handle_memory_search(fanout._memory_input(plan))
        assert _keys(out)[:1] == ["local"]
        assert out.results[0].below_threshold is True
        assert await _leading_answer("AccountSweep", k) == "local"


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("kind", ["overlap", "same key"])
async def test_a_match_from_elsewhere_cannot_mask_the_local_answer(
    world: SimpleNamespace, kind: str
) -> None:
    _hold(world, old=(ELSEWHERE,), local=(HERE,))
    old, local = world.hits_by_ns["ns"]
    shared = "accounts/review"
    local = replace(
        local,
        status="active",
        verified=True,
        distance=0.32,
        rank_score=0.68,
        content_excerpt="Checking the regional payment journal.",
    )
    old = replace(
        old,
        status="active",
        verified=True,
        distance=0.82,
        rank_score=0.18,
        content_excerpt="AccountSweep requires checking the regional payment journal.",
    )
    if kind == "same key":
        old = replace(
            old, memory_key=shared, identity=("a", "-", "old_session"), session_id="old_session"
        )
        local = replace(
            local,
            memory_key=shared,
            identity=("a", "-", "local_session"),
            session_id="local_session",
            content_excerpt="When this alarm fires, check the reconciliation report first.",
        )
    world.hits_by_ns["ns"] = [local, old]
    for k in (1, 2):
        plan = await search_plan(org="o", namespace="ns", query="AccountSweep", top_k=k)
        out = await handle_memory_search(fanout._memory_input(plan))
        assert _keys(out)[:1] == [local.memory_key]
        if kind == "same key":
            assert out.results[0].session_id == "local_session"
        assert await _leading_answer("AccountSweep", k) == local.memory_key


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("changed", ["code", "upstream", "kind", "removed", "rejected", "current"])
@pytest.mark.parametrize(("similarity", "overlap"), [(0.12, False), (0.68, True), (0.68, False)])
async def test_a_named_fact_keeps_an_alternative_until_its_last_check(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
    similarity: float,
    overlap: bool,
) -> None:
    from server.memory.app import code_link_reads
    from server.memory.app.search import output

    key = "accounts/review"
    kind = "hypothesis" if changed == "kind" else "semantic"
    tags = (HERE, "kind-status:refuted") if changed == "kind" else (HERE,)
    _hold(world, **{"guide": (HERE,), key: tags})
    guide, named = world.hits_by_ns["ns"]
    passage = "AccountSweep requires checking the regional payment journal."
    alternative = (
        "Checking the regional payment journal."
        if overlap
        else "Look in the reconciliation report first."
    )
    world.hits_by_ns["ns"] = [
        replace(guide, status="active", content_excerpt=alternative),
        replace(
            named,
            memory_type=kind,
            status="active",
            distance=1.0 - similarity,
            rank_score=similarity,
            content_excerpt=passage,
        ),
    ]

    if changed == "rejected":
        world.heads[key] = {"status": "rejected"}

    async def annotate(input: Any, hits: list[Any]) -> list[Any]:
        if changed == "removed":
            hits[:] = [h for h in hits if h.memory_key != key]
        for h in hits:
            h._code_ranked_down = changed == "code" and h.memory_key == key
        return []

    async def upstream(input: Any, hits: list[Any], *, move: bool) -> None:
        for h in hits:
            h._upstream_ranked_down = move and changed == "upstream" and h.memory_key == key

    monkeypatch.setattr(code_link_reads, "annotate_hits", annotate)
    monkeypatch.setattr(output, "flag_upstream", upstream)
    credited: list[list[str]] = []

    async def touch(ctx: Any, decision: Any) -> None:
        credited.append(sorted(h.memory_key for h in ctx.final_hits))

    monkeypatch.setattr(handler, "_schedule_auto_touch", touch)
    for k in (1, 2):
        assert await _leading_answer(key, k) == (key if changed == "current" else "guide")
        plan = await search_plan(org="o", namespace="ns", query=key, top_k=k)
        out = await handle_memory_search(fanout._memory_input(plan))
        assert credited[-1] == sorted(_keys(out))
        if changed == "current" and overlap:
            assert _keys(out) == [key]
        if changed in {"rejected", "removed"}:
            assert _keys(out) == ["guide"]
            assert not out.abstain
        if changed == "code" and similarity < 0.3:
            # The verdict measures relevance before the stale-code move.
            assert out.abstain and out.abstain_code == "below_threshold"


@pytest.mark.parametrize("key", ["accounts/review", "tracker/INC381947"])
async def test_a_named_fact_does_not_reverse_a_requested_demotion(
    world: SimpleNamespace, key: str
) -> None:
    _hold(world, **{"guide": (HERE,), key: (HERE, "noise")})
    guide, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [guide, replace(named, distance=0.5, rank_score=-999.50)]
    for k in (1, 2):
        assert (await _order(query=key, top_k=k, demote_tags=["noise"]))[0] == "guide"


def _path_match(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, key: str, score: float
) -> None:
    from server.memory.app.search import key_match

    _hold(world, guide=(HERE,))

    async def read(*_: Any) -> list[dict[str, Any]]:
        return [
            {
                "memory_key": key,
                "agent": "a",
                "user_id": "-",
                "session_id": "-",
                "version": 1,
                "similarity": score,
                "status": "active",
                "content_excerpt": "The alert cleared after restarting the service.",
                "tags": [HERE, "noise"],
            }
        ]

    async def heads(keys: Any) -> dict[Any, Any]:
        return {k: {"version": 1, "status": "active", "tags": [HERE]} for k in keys}

    monkeypatch.setattr(key_match, "_named_rows", read)
    patch_handler_name(monkeypatch, "guidance_heads", heads)
    patch_handler_name(monkeypatch, "judged_heads", heads)


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("size", [1, 2, 3])
async def test_a_changed_shared_fact_cannot_replace_a_rejected_name(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    from server.memory.app.search import guidance
    from server.memory.domain.search_types import SHARED_AGENT

    key = "accounts/review"
    _hold(world, **{"edited": (), "guide": (), key: ()})
    # Both the name and its first substitute changed after retrieval. Only the guide
    # retains the same text at the newer version.
    world.hits_by_ns["ns"] = [
        replace(
            row,
            status="active",
            identity=(SHARED_AGENT, "-", "-"),
            content_sha256=digest * 64,
            distance=1.0 - score,
            rank_score=score,
        )
        for row, digest, score in zip(
            world.hits_by_ns["ns"], "abc", (0.69, 0.66, 0.16), strict=True
        )
    ]

    async def heads(org: str, keys: Any) -> dict[Any, Any]:
        return {
            k: {"version": 2, "content_sha256": ("b" if k[-1] == "guide" else "d") * 64}
            for k in keys
        }

    monkeypatch.setattr(guidance, "shared_guidance_heads", heads)
    out = await handler.handle_memory_search_op(
        _asked(query=key, scope="shared", top_k=size, paging=True)
    )
    assert _keys(out) == ["guide"]
    assert not out.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("leg", ["recency", "lexical", "unmatched"])
@pytest.mark.parametrize("current", ["active", "conflicted", "duplicate"])
async def test_an_ordinary_fact_survives_reindexing_on_the_next_page(
    world: SimpleNamespace, current: str, leg: str
) -> None:
    from server.memory.app.retrieval.pool import _recency_backfill
    from server.memory.app.retrieval.side_legs import (
        _fetch_unmatched_candidates,
        _lexical_recall_fallback,
    )
    from server.memory.store.rows import reemit_version
    from tests.unit.test_memory_search_service import StubCH, _q

    _hold(world, guide=(HERE,))
    [guide] = world.hits_by_ns["ns"]
    row = {
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "namespace": "ns",
        "memory_key": "second",
        "memory_type": "semantic",
        "content_excerpt": "rule about the second policy",
        "source_class": "asserted",
        "distance": 0.2,
        "tags": [HERE],
        "status": "active",
        "version": reemit_version({"version": 42}),
        "content_sha256": "a" * 64,
        "lex_score": 1,
        "confidence": 0.8,
    }
    query = "procurement approval rule"
    q = _q(
        org="o",
        agent="a",
        tags=[HERE],
        query_text=query,
        search_mode="bm25_hybrid",
        recency_intent=True,
        recency_pool_weight=0.3,
        include_top_n_unmatched=2,
    )
    ch = StubCH()
    ch.query_all_returns.append([row])
    if leg == "lexical":
        ch.query_all_returns.append([row])
        [second] = await _lexical_recall_fallback(ch, q)
    elif leg == "unmatched":
        [second] = await _fetch_unmatched_candidates(ch, q, [guide], limit=2)
    else:
        guide, second = await _recency_backfill(ch, q, [guide])
    world.hits_by_ns["ns"] = [
        replace(guide, source_class="asserted", status="active", content_sha256="b" * 64),
        replace(second, rank_score=0.7),
    ]
    world.heads["guide"] = {"content_sha256": "b" * 64, "source_class": "asserted"}
    world.heads["second"] = {"version": 42, "source_class": "asserted", "content_sha256": "a" * 64}
    first = await handler.handle_memory_search_op(
        _asked(
            paging=True, top_k=1, query=query, search_mode="bm25_hybrid", include_top_n_unmatched=2
        )
    )
    assert _keys(first) == ["guide"] and first.next_page
    world.heads["second"]["status"] = current
    after = await handler.handle_memory_search_op(_asked(page=first.next_page, top_k=1))
    assert _keys(after) == (["second"] if current == "active" else [])
    assert not after.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("changed", [False, True])
async def test_a_ranked_page_checks_the_whole_value_that_supplied_a_chunk(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    """The same passage can occur in two versions with different endings."""
    from server.core.hashing import canonical_json, sha256_value
    from server.memory.app.retrieval.pool import SetRows, _set_chunk_rows, fold_set_chunks
    from server.memory.app.search import payload
    from server.memory.app.set_chunks import set_chunk_identities
    from server.memory.domain.search_types import SearchQuery, row_key_of
    from tests.unit.test_memory_search_service import StubCH

    _hold(world, guide=(HERE,), second=(HERE,))
    guide, fact = world.hits_by_ns["ns"]
    body = "The rule in full. " * 180
    index, sha = min(set_chunk_identities(body, "semantic", "second"))
    part = replace(
        fact,
        memory_key=f"chunk:memory.set:second:{index}",
        parent_memory_key="second",
        memory_type="episodic",
        source="chunk",
        status="",
        content_sha256="",
        chunk_sha256=sha,
        row_namespace="ns",
    )
    q = SearchQuery(
        org="o",
        namespace="ns",
        scope="private",
        agent="a",
        embedding_model="m",
        query_vec=[0.1],
        top_k=5,
    )

    async def searched() -> SetRows:
        row = {
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "second",
            "version": 8,
            "tags": [HERE],
            "source_class": "asserted",
        }
        return SetRows(
            frozenset({("a", "-", "second")}),
            [row],
            {row_key_of("ns", row): (canonical_json(body), "semantic")},
        )

    parents = await _set_chunk_rows(StubCH(), q, [part], searched())
    [hit] = fold_set_chunks([part], parents)
    world.hits_by_ns["ns"] = [guide, hit]
    world.heads["second"] = {
        "version": 7,
        "content_sha256": sha256_value(body),
        "source_class": "asserted",
        "memory_type": "semantic",
    }
    first = await handler.handle_memory_search_op(_asked(paging=True, top_k=1))
    assert _keys(first) == ["guide"] and first.next_page
    if changed:
        world.heads["second"].update(version=9, content_sha256=sha256_value(body + "Updated."))

    async def read(*args: Any, **kwargs: Any) -> list[Any]:
        assert not changed
        return [
            SimpleNamespace(
                memory_key="second", value=body, version=7, content_sha256=sha256_value(body)
            )
        ]

    monkeypatch.setattr(store, "get_many_by_keys", read)
    monkeypatch.setattr(payload, "note_row", lambda row: None)
    after = await handler.handle_memory_search_op(_asked(page=first.next_page, bodies="unit"))
    assert after.stale_dropped == int(changed)
    assert [h.content_excerpt for h in after.results] == ([] if changed else [body])


async def test_a_passage_read_keeps_the_search_within_its_sessions(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.search import payload

    _hold(world, guide=(HERE,))
    search = _asked(session_ids=["first", "second"])
    rows = (await handler.handle_memory_search_op(search)).results
    assert rows

    async def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "memory_belief_sources" in sql:
            name = payload.memory_name(rows[0], search.namespace)
            return [{"evidence_id": "source", "name": name, "namespace": name[0]}]
        assert "memory_evidence" in sql and "session_id IN {sessions:Array(String)}" in sql
        assert params["sessions"] == ["first", "second"]
        [(name, eid)] = params["pairs"]
        body = {"body": "within the session", "source_class": "external"}
        return [{"namespace": name, "eid": eid, **body}]

    monkeypatch.setattr(payload, "get_client", lambda: SimpleNamespace(query_all=read))
    found = await payload._source_passages(rows, search)
    assert len(found) == 1


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("sentinel", ["-", "", "capture"])
async def test_a_ranked_page_pins_the_same_source_filters_as_the_first_page(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, sentinel: str
) -> None:
    from server.memory.app.search import payload

    _hold(world, guide=(HERE,), second=(HERE,))

    async def values(writer: Any, names: list[str], **kwargs: Any) -> list[Any]:
        return [
            SimpleNamespace(memory_key=name, value=f"whole {name}", version=1) for name in names
        ]

    monkeypatch.setattr(store, "get_many_by_keys", values)
    monkeypatch.setattr(payload, "note_row", lambda row: None)
    requests = []

    async def passages(hits: list[Any], input: Any) -> dict[Any, Any]:
        requests.append((input.user_id, input.session_id, input.run_id, set(input.session_ids)))
        return {
            payload.memory_name(h, input.namespace): payload._Passage(
                h.memory_key, f"passage {h.memory_key}", (0, 0), "external", False
            )
            for h in hits
        }

    monkeypatch.setattr(payload, "_source_passages", passages)
    fields: dict[str, Any] = {"run_id": sentinel, "user_id": sentinel, "session_id": sentinel}
    sessions = {"s-writer", "s-other"}
    if sentinel == "capture":
        sessions.add(sentinel)
    fields["session_ids"] = sorted(sessions)
    first = await handler.handle_memory_search_op(
        _asked(top_k=1, paging=True, bodies="source", **fields)
    )
    assert _keys(first) == ["guide"] and first.next_page
    page = await handler.handle_memory_search_op(
        _asked(page=first.next_page, bodies="source", **fields)
    )
    assert _keys(page) == ["second"]
    assert page.results[0].content_excerpt == "passage second"
    value = "capture" if sentinel == "capture" else None
    continued = await handler.handle_memory_search_op(_asked(page=first.next_page, bodies="source"))
    assert continued.results[0].content_excerpt == "passage second"
    assert requests == [(value, value, value, sessions)] * 3


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("field", ["run_id", "user_id", "session_id", "session_ids"])
async def test_a_ranked_page_cannot_substitute_another_source_filter(
    world: SimpleNamespace, field: str
) -> None:
    from server.core.errors import ValidationError

    _hold(world, guide=(HERE,), second=(HERE,))
    first = await handler.handle_memory_search_op(
        _asked(
            top_k=1,
            paging=True,
            bodies="full",
            run_id="capture",
            user_id="reader",
            session_id="s-writer",
            session_ids=["s-writer", "second"],
        )
    )
    assert _keys(first) == ["guide"] and first.next_page
    other = ["different"] if field == "session_ids" else "different"
    with pytest.raises(ValidationError, match=field):
        await handler.handle_memory_search_op(
            _asked(page=first.next_page, bodies="source", **{field: other})
        )


@pytest.mark.usefixtures("pages")
async def test_a_ranked_page_without_the_source_filter_keeps_the_fact(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.search import payload

    _hold(world, guide=(HERE,), second=(HERE,))
    first = await handler.handle_memory_search_op(
        _asked(top_k=1, paging=True, bodies="full", run_id="capture")
    )
    held = await search_pages.read_parked(search_pages.get_client(), "o", "ns", first.next_page)
    assert held is not None
    held[2].pop("source_filter", None)
    asked = _asked(page=first.next_page, bodies="source")
    asked._parked = held

    async def no_sources(*args: Any, **kwargs: Any) -> None:
        pytest.fail("the page cannot identify which sources to read")

    monkeypatch.setattr(payload, "_source_passages", no_sources)
    page = await handler.handle_memory_search_op(asked)
    assert _keys(page) == ["second"]
    assert page.results[0].content_excerpt == "fact about second"


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("bodies", ["unit", "source"])
@pytest.mark.parametrize("change", ["none", "reindex", "newer", "different", "over_budget"])
async def test_a_ranked_page_reads_the_body_of_the_checked_fact(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, bodies: str, change: str
) -> None:
    """The page's body read can race a replacement, even one with the same version."""
    from server.memory.app.search import payload

    _hold(world, guide=(HERE,), second=(HERE, SESSION))
    guide, second = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        guide,
        replace(
            second,
            source_class="asserted",
            status="active",
            content_sha256="a" * 64,
            version=8 if change == "reindex" else 7,
        ),
    ]
    world.heads["second"] = {
        "version": 7,
        "content_sha256": "a" * 64,
        "source_class": "asserted",
    }
    body = "The rule in full. " * 100
    passage = "A receipt for this rule. " * 70
    reads = []

    async def read(who: Any, keys: Any, **kw: Any) -> list[Any]:
        reads.append((who.session_id, list(keys), kw["exclude_high_sensitivity"]))
        return [
            SimpleNamespace(
                memory_key="second",
                value=body,
                version=8 if change == "newer" else 7,
                content_sha256=("b" if change == "different" else "a") * 64,
            )
        ]

    async def passages(hits: list[Any], input: Any) -> dict[Any, Any]:
        return {
            payload.memory_name(h, input.namespace): payload._Passage(
                "receipt", passage, (0, 0), "external", False
            )
            for h in hits
        }

    monkeypatch.setattr(store, "get_many_by_keys", read)
    monkeypatch.setattr(payload, "note_row", lambda row: None)
    monkeypatch.setattr(payload, "_source_passages", passages)
    first = await handler.handle_memory_search_op(_asked(paging=True, top_k=1))
    assert _keys(first) == ["guide"] and first.next_page
    after = await handler.handle_memory_search_op(
        _asked(
            page=first.next_page,
            bodies=bodies,
            body_budget_tokens=200 if change == "over_budget" else 4000,
        )
    )
    [hit] = after.results
    assert reads == [("s-writer", ["second"], True)]
    if change in {"newer", "different", "over_budget"}:
        assert hit.content_excerpt == second.content_excerpt
        assert after.bodies_returned == 0
        if change == "over_budget":
            assert after.bodies_elided == 1 and hit.body_truncated and "memory.get" in hit.next
    else:
        assert after.bodies_returned == 1
        assert hit.content_excerpt == (body if bodies == "unit" else passage)
        assert hit.source_class == ("asserted" if bodies == "unit" else "external")
        assert not hit.body_truncated


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("version", [7, 8])
@pytest.mark.parametrize("edit", ["none", "type", "source", "status", "body"])
@pytest.mark.parametrize(
    "view", ["external", "verified", "verified_external", "chunk", "chunk_source"]
)
async def test_a_cut_checks_the_fact_behind_the_served_passage(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    view: str,
    edit: str,
    version: int,
) -> None:
    from server.memory.app.retrieval.pool import ChunkId, SetChunkRow, fold_set_chunks
    from server.memory.app.search import payload
    from server.memory.app.set_chunks import set_chunk_identities

    _hold(world, guide=(HERE,), second=(HERE,))
    guide, fact = world.hits_by_ns["ns"]
    guide = replace(guide, status="active", source_class="asserted", rank_score=1.0)
    body = "Purchasing policy for the report, with supplementary lines. " * 50
    verified = view in ("verified", "verified_external")
    fact = replace(
        fact,
        status="active",
        source_class="asserted",
        verified=verified,
        rank_score=0.7,
        version=version,
        content_sha256="a" * 64,
    )
    if view.startswith("chunk"):
        index, sha = min(set_chunk_identities(body, "semantic", "second"))
        part = replace(
            fact,
            memory_key=f"chunk:memory.set:second:{index}",
            parent_memory_key="second",
            memory_type="episodic",
            source="chunk",
            status="",
            content_sha256="",
            chunk_sha256=sha,
            row_namespace="ns",
        )
        [fact] = fold_set_chunks(
            [part],
            {
                ChunkId("a", "-", "second", index, sha, "ns"): SetChunkRow(
                    ("a", "-", "-"), version, (HERE,), "asserted", False
                )
            },
        )
    world.hits_by_ns["ns"] = [guide, fact]
    world.heads["second"] = {
        "version": 7,
        "memory_type": "semantic",
        "content_sha256": "a" * 64,
        "source_class": "asserted",
        "status": "active",
        "verified_by": "human:reviewer" if verified else "",
        "verified_sha256": "a" * 64 if verified else "",
    }

    async def read(*args: Any, **kw: Any) -> list[Any]:
        return [
            SimpleNamespace(
                memory_key="second",
                value=body,
                version=7,
                content_sha256="a" * 64,
                memory_type="semantic",
                status="active",
                source_class="asserted",
            )
        ]

    passage = "Check the original receipt."
    source = "asserted" if view == "verified" else "external"

    async def passages(hits: list[Any], input: Any) -> dict[Any, Any]:
        return {
            payload.memory_name(h, input.namespace): payload._Passage(
                "receipt", passage, (0, 0), source, False
            )
            for h in hits
            if h.memory_key == "second"
        }

    monkeypatch.setattr(store, "get_many_by_keys", read)
    monkeypatch.setattr(payload, "note_row", lambda row: None)
    monkeypatch.setattr(payload, "_source_passages", passages)
    whole = view == "chunk"
    asked = _asked(top_k=2, bodies="unit" if whole else "source")
    out = await handler.handle_memory_search_op(asked)
    assert _keys(out) == ["guide", "second"]
    shown = out.results[1]
    assert shown.content_excerpt == (body if whole else passage)
    assert shown.source_class == ("asserted" if whole else source)
    assert "row_fact" not in shown.model_dump()
    assert not shown.verified
    cut = await search_pages.memory_search_parker(out, None, asked)([shown.model_dump()], 1)
    assert cut

    from server.memory.app.search import guidance

    async def changed(org: str, rows: list[dict[str, Any]]) -> list[str]:
        return ["changed" if row.get("content_sha256") == "a" * 64 else "fresh" for row in rows]

    monkeypatch.setattr(guidance, "guidance_code_states", changed)
    if edit != "none":
        changes = {
            "type": {"memory_type": "reflection"},
            "source": {"source_class": "external"},
            "status": {"status": "proposed"},
            "body": {"content_sha256": "b" * 64},
        }
        world.heads["second"].update(version=9, **changes[edit])
    page = await handler.handle_memory_search_op(MemorySearchInput.model_validate(cut.arguments))
    assert _keys(page) == (["second"] if edit == "none" else [])
    if edit == "none":
        [kept] = page.results
        assert kept.use_guidance is not None
        assert kept.code_state == kept.use_guidance.freshness.code == "changed"
        if verified:
            assert kept.use_guidance.review == "unknown"
        assert (kept.content_excerpt, kept.source_class, kept.verified) == (
            shown.content_excerpt,
            shown.source_class,
            False,
        )


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("memory_type", ["semantic", "reflection"])
async def test_a_continuation_rechecks_the_memory_type_even_without_an_exact_match(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, shared: bool, memory_type: str
) -> None:
    from server.memory.app.search import guidance
    from server.memory.domain.search_types import SHARED_AGENT

    _hold(world, guide=(), second=())
    world.hits_by_ns["ns"] = [
        replace(
            hit,
            status="active",
            identity=(SHARED_AGENT, "-", "-") if shared else hit.identity,
            content_sha256=digest * 64,
        )
        for hit, digest in zip(world.hits_by_ns["ns"], "ab", strict=True)
    ]
    world.heads = {
        hit.memory_key: {
            "version": 1,
            "memory_type": "semantic",
            "content_sha256": hit.content_sha256,
        }
        for hit in world.hits_by_ns["ns"]
    }

    async def heads(org: str, keys: Any) -> dict[Any, Any]:
        return {k: world.heads[k[-1]] for k in keys}

    monkeypatch.setattr(guidance, "shared_guidance_heads", heads)
    asked = _asked(scope="shared", paging=True, top_k=1) if shared else _asked(paging=True, top_k=1)
    first = await handler.handle_memory_search_op(asked)
    assert _keys(first) == ["guide"] and first.next_page
    world.heads["second"].update(memory_type=memory_type, version=2)
    after = await handler.handle_memory_search_op(_asked(page=first.next_page, top_k=1))
    assert _keys(after) == (["second"] if memory_type == "semantic" else [])
    assert not after.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("head", ["same", "type", "changed", "timeout", "older_tags", "reindexed"])
async def test_a_named_shared_fact_must_match_its_current_body(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, head: str
) -> None:
    from server.memory.app.search import guidance
    from server.memory.domain.search_types import SHARED_AGENT

    key = "accounts/review"
    _hold(world, **{"guide": (HERE,), key: (HERE,)})
    guide, named = world.hits_by_ns["ns"]
    identity = (SHARED_AGENT, "-", "-")
    world.hits_by_ns["ns"] = [
        replace(guide, status="active", identity=identity, content_sha256="d" * 64),
        replace(
            named,
            status="active",
            identity=identity,
            tags=[] if head == "reindexed" else [HERE],
            version={"older_tags": 3, "reindexed": 4}.get(head, 1),
            content_sha256="a" * 64,
            distance=0.88,
            rank_score=0.12,
        ),
    ]

    async def heads(org: str, keys: Any) -> dict[Any, Any]:
        if head == "timeout":
            raise TimeoutError
        digests = {"guide": "d", key: "b" if head == "changed" else "a"}
        return {
            k: {
                "version": 2,
                "content_sha256": digests[k[-1]] * 64,
                "memory_type": "reflection" if head == "type" and k[-1] == key else "semantic",
            }
            for k in keys
        }

    monkeypatch.setattr(guidance, "shared_guidance_heads", heads)
    out = await handler.handle_memory_search_op(
        _asked(query=key, scope="shared", top_k=1, paging=True)
    )
    same_body = head in ("same", "reindexed")
    assert _keys(out) == ([key] if same_body else ["guide"])
    if not same_body:
        assert not out.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("mode", ["drop", "ids_only", "readmit"])
@pytest.mark.parametrize("k", [1, 2])
async def test_a_match_by_path_keeps_the_floor_on_every_page(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, mode: str, k: int
) -> None:
    key = "tracker/INC381947"
    _path_match(world, monkeypatch, key, 0.12)
    credited: list[str] = []

    async def touch(ctx: Any, decision: Any) -> None:
        credited.extend(h.memory_key for h in ctx.final_hits)

    monkeypatch.setattr(handler, "_schedule_auto_touch", touch)
    asked = _asked(query=key, top_k=k, min_similarity=0.60, floor_mode=mode, paging=True)
    out = await handler.handle_memory_search_op(asked)
    assert sorted(credited) == sorted(_keys(out))
    results = list(out.results)
    if out.next_page:
        page = await handler.handle_memory_search_op(_asked(page=out.next_page))
        assert not page.next_page
        results.extend(page.results)
    expected = ["guide"] if mode == "drop" else ["guide", key]
    assert [h.memory_key for h in results] == expected
    if mode != "drop":
        row = results[-1]
        assert bool(row.content_excerpt) == (mode == "readmit")
        assert row.score_components.get("below_floor")


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("paged", [False, True])
@pytest.mark.parametrize("explain", [False, True])
@pytest.mark.parametrize("choice", ["ids_only", "readmit"])
@pytest.mark.parametrize("bodies", ["unit", "source"])
async def test_a_weak_path_match_cannot_recover_its_text_through_a_later_read(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    choice: str,
    bodies: str,
    paged: bool,
    explain: bool,
) -> None:
    from server.memory.app.search import payload

    key = "tracker/INC381947"
    _path_match(world, monkeypatch, key, 0.12)
    units: list[str] = []
    sources: list[str] = []

    async def values(writer: Any, names: list[str], **kwargs: Any) -> list[Any]:
        units.extend(names)
        return [
            SimpleNamespace(memory_key=name, value=f"whole {name}", version=1) for name in names
        ]

    async def passages(hits: list[Any], input: Any) -> dict[Any, Any]:
        sources.extend(hit.memory_key for hit in hits)
        return {
            payload.memory_name(h, input.namespace): payload._Passage(
                h.memory_key, f"passage {h.memory_key}", (0, 0), "external", False
            )
            for h in hits
        }

    monkeypatch.setattr(store, "get_many_by_keys", values)
    monkeypatch.setattr(payload, "_source_passages", passages)
    monkeypatch.setattr(payload, "note_row", lambda row: None)
    out = await handler.handle_memory_search_op(
        _asked(
            query=key,
            top_k=1 if paged else 2,
            min_similarity=0.60,
            floor_mode=choice,
            bodies="full" if paged else bodies,
            paging=paged,
            explain=explain,
        )
    )
    if paged:
        assert _keys(out) == ["guide"] and out.next_page
        out = await handler.handle_memory_search_op(_asked(page=out.next_page, bodies=bodies))
        assert _keys(out) == [key]
    else:
        assert _keys(out) == ["guide", key]
    whole = choice == "readmit"
    expected = f"whole {key}" if bodies == "unit" else f"passage {key}"
    assert out.results[-1].content_excerpt == (expected if whole else "")
    assert (key in units) == whole
    assert (key in sources) == (whole and bodies == "source")
    assert out.bodies_returned == int(not paged) + int(whole)


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize(
    "edit",
    [
        "conflicted",
        "strong",
        "active",
        "code",
        "source",
        "type",
        "session",
        "weak_session",
        "included_session",
    ],
)
@pytest.mark.parametrize("explain", [False, True])
async def test_a_cut_reply_rechecks_the_named_fact_against_the_answer_floor(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, edit: str, explain: bool
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    key = "accounts/review"
    _verified_path(world, key)
    (hit,) = world.hits_by_ns["ns"]
    if edit in {"strong", "session", "included_session"}:
        world.hits_by_ns["ns"] = [replace(hit, rank_score=0.9, distance=0.1)]
    if edit == "code":
        world.hits_by_ns["ns"] = [replace(hit, verified=False)]
        world.heads[key].update(verified_by="", verified_sha256="")
    asked = SearchInput(
        org="o",
        namespace="ns",
        query=key,
        top_k=1,
        sections=["memory"],
        namespace_scope="this",
        explain=explain,
        include_scoped=edit == "included_session",
    )
    out = await handle_search(asked)
    assert [h.memory_key for h in out._memory_hits] == [key]
    cut = await parked.park(
        op="search.query", auth=None, input=asked, result=out, kept=0, dropped=1
    )
    assert cut
    if edit == "code":
        from server.memory.app.search import guidance

        async def changed(org: str, rows: list[Any]) -> list[str]:
            return ["changed"] * len(rows)

        # A fresh search ranks by its link read. A parked row reads the
        # current state from the code evidence in its guidance instead.
        _changed_code(monkeypatch, key)
        monkeypatch.setattr(guidance, "guidance_code_states", changed)
    elif edit.endswith("session"):
        world.heads[key].update(version=2, tags=[HERE, "scope:session"])
    elif edit == "source":
        world.heads[key].update(version=2, source_class="external")
    elif edit == "type":
        world.heads[key].update(version=2, memory_type="reflection")
    else:
        world.heads[key].update(version=2, status="conflicted" if edit == "strong" else edit)
    fresh = await handle_search(asked)
    expected = (
        [key]
        if edit in {"active", "strong", "included_session"} or (edit == "code" and explain)
        else []
    )
    assert [h.memory_key for h in fresh._memory_hits] == expected
    again = await handle_search(SearchInput.model_validate({**cut.arguments, "query": "next"}))
    assert [h.memory_key for h in again._memory_hits] == expected
    if edit == "code" and explain:
        assert again._memory_hits[0].below_threshold
        assert again._memory_hits[0].code_state == "changed"
    if edit == "strong":
        assert again._memory_hits[0].status == "conflicted"


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("places", [0, 1, 3])
async def test_an_exact_guide_can_fill_a_vacancy_beyond_the_movement_limit(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, places: int
) -> None:
    monkeypatch.setattr(settings, "memory_search_code_changed_places", places)
    old = [f"old{i}" for i in range(4)]
    keys = ["ordinary", *old, "approved"]
    _hold(world, **{key: (HERE,) for key in keys})
    texts = [
        "Look up the documents for manual processing.",
        *(f"AccountSweep needs inspection under region number {i}." for i in range(len(old))),
        "AccountSweep requires a regional receipt review.",
    ]
    world.hits_by_ns["ns"] = [
        replace(
            hit,
            content_excerpt=text,
            status="active",
            rank_score=score,
            distance=1 - score,
            verified=True,
            content_sha256="a" * 64,
        )
        for i, (hit, text) in enumerate(zip(world.hits_by_ns["ns"], texts, strict=True))
        for score in [0.9 - i / 99]
    ]
    world.heads = {
        key: {
            "status": "rejected" if key in old else "active",
            "version": 2 if key in old else 1,
            "content_sha256": "a" * 64,
            "verified_sha256": "a" * 64,
            "verified_by": "reviewer",
            "actor": "another",
        }
        for key in keys
    }
    plan = await search_plan(org="o", namespace="ns", query="AccountSweep", top_k=1)
    asked = fanout._memory_input(plan)
    out = await handle_memory_search(asked)
    assert _keys(out) == ["approved"]
    assert out.next_page
    rest = await handle_memory_search(asked.model_copy(update={"page": out.next_page}))
    assert _keys(rest) == ["ordinary"]
    assert not rest.next_page


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("places", [0, 3])
async def test_rejected_mentions_leave_room_for_an_eligible_guide(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, places: int
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search.handler import handle_search

    monkeypatch.setattr(settings, "memory_search_code_changed_places", places)
    _hold(world, guide=(HERE,), old=(HERE,), removed=(HERE,), obsolete=(HERE,), declined=(HERE,))
    held = world.hits_by_ns["ns"][: max(2, places + 1) + 1]
    bodies = [
        "Inspect the latest gateway records for failures.",
        "AccountSweep checks the payment journal.",
        "AccountSweep checks the network control rules.",
        "AccountSweep checks the old record.",
        "AccountSweep checks the latest snapshot.",
    ]
    world.hits_by_ns["ns"] = [
        replace(
            hit, status="active", content_excerpt=bodies[i], distance=1 - score, rank_score=score
        )
        for i, hit in enumerate(held)
        for score in [0.9 if i == 0 else 0.66 - i / 100]
    ]
    world.heads = {hit.memory_key: {"status": "rejected", "version": 2} for hit in held[1:]}
    out = await handle_search(
        SearchInput(
            org="o",
            namespace="ns",
            query="AccountSweep",
            top_k=1,
            sections=["memory"],
            namespace_scope="this",
        )
    )
    assert [h.memory_key for h in out._memory_hits] == ["guide"]


@pytest.mark.parametrize("changed", ["memory_type", "source_class", "tags"])
@pytest.mark.parametrize("filtered", [True, False])
async def test_a_matching_body_cannot_keep_an_old_type_or_provenance(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, changed: str, filtered: bool
) -> None:
    from server.memory.app.search import key_match

    key = "accounts/review"
    _hold(world, guide=(HERE,))
    fact = {
        "memory_key": key,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "version": 1,
        "status": "active",
        "tags": [HERE],
        "source_class": "asserted",
        "memory_type": "semantic",
        "content_sha256": "a" * 64,
        "content_excerpt": "Use the payment journal.",
        "similarity": 0.12,
    }

    async def read(*_: Any) -> list[dict[str, Any]]:
        return [fact]

    async def heads(keys: Any) -> dict[Any, Any]:
        now = {"memory_type": "reflection", "source_class": "external", "tags": [HERE, "fresh"]}
        return {
            k: (
                {**fact, "version": 2, changed: now[changed]}
                if k[-1] == key
                else {"version": 1, "status": "active", "tags": [HERE]}
            )
            for k in keys
        }

    monkeypatch.setattr(key_match, "_named_rows", read)
    patch_handler_name(monkeypatch, "guidance_heads", heads)
    patch_handler_name(monkeypatch, "judged_heads", heads)
    more = {"memory_type": "semantic"} if filtered else {}
    results = await _order(query=key, top_k=1, **more)
    assert results == ([key] if changed == "tags" else ["guide"])


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("explain", [True, False])
@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.parametrize("version", [2, 4])
async def test_a_cut_checks_the_fact_that_gave_a_passage_its_name_match(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    explain: bool,
    revoke: bool,
    version: int,
) -> None:
    from server.memory.app.search import payload

    key = "accounts/review"
    body = _verified_path(world, key)
    (fact,) = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [replace(fact, version=version, source_class="asserted")]
    world.heads[key].update(version=2, source_class="asserted", verified_by="human:reviewer")

    async def read(*args: Any, **kw: Any) -> list[Any]:
        return [SimpleNamespace(memory_key=key, value=body, version=2, content_sha256="a" * 64)]

    async def passages(hits: list[Any], input: Any) -> dict[Any, Any]:
        return {
            payload.memory_name(h, input.namespace): payload._Passage(
                "receipt", "Check the original receipt.", (0, 0), "external", False
            )
            for h in hits
        }

    monkeypatch.setattr(store, "get_many_by_keys", read)
    monkeypatch.setattr(payload, "note_row", lambda row: None)
    monkeypatch.setattr(payload, "_source_passages", passages)
    asked = _asked(query="AccountSweep", top_k=1, bodies="source", explain=explain)
    out = await handler.handle_memory_search_op(asked)
    [hit] = out.results
    assert hit._named_basis == "symbol"
    assert not hit.verified and hit.source_class == "external"
    cut = await search_pages.memory_search_parker(out, None, asked)([hit.model_dump()], 0)
    assert cut
    if revoke:
        world.heads[key].update(version=6, verified_by="", verified_sha256="")
        assert _keys(await handler.handle_memory_search_op(asked)) == []
    page = await handler.handle_memory_search_op(MemorySearchInput.model_validate(cut.arguments))
    assert _keys(page) == ([] if revoke else [key])
    if not revoke:
        [passage] = page.results
        assert not passage.verified
        assert passage.content_excerpt == "Check the original receipt."
        assert passage.use_guidance.review == "unknown"


def _verified_path(world: SimpleNamespace, key: str) -> str:
    _hold(world, **{key: (HERE,)})
    (hit,) = world.hits_by_ns["ns"]
    text = "AccountSweep needs the payment report."
    world.hits_by_ns["ns"] = [
        replace(
            hit,
            content_excerpt=text,
            distance=0.88,
            rank_score=0.12,
            status="active",
            verified=True,
            content_sha256="a" * 64,
        )
    ]
    world.heads[key] = {
        "content_sha256": "a" * 64,
        "verified_sha256": "a" * 64,
        "verified_by": "reviewer",
    }
    return text


@pytest.mark.parametrize(
    ("source", "stored", "match"),
    [("", "", True), ("imported", "", True), ("asserted", "", False), ("", "asserted", False)],
)
async def test_a_vector_rewrite_compares_the_effective_source_of_a_named_fact(
    world: SimpleNamespace, source: str, stored: str, match: bool
) -> None:
    key = "accounts/review"
    _verified_path(world, key)
    (hit,) = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [replace(hit, version=4, source_class=source)]
    world.heads[key].update(version=2, source_class=stored)
    out = await handler.handle_memory_search_op(_asked(query=key, top_k=1))
    assert _keys(out) == ([key] if match else [])


def _change_after_first_page(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, key: str, change: str
) -> None:
    from server.memory.app import code_link_reads
    from server.memory.app.search import guidance
    from server.memory.store import reads

    monkeypatch.setattr(settings, "memory_code_links_enabled", change != "disabled_code")
    full = dict(
        world.heads[key],
        namespace="ns",
        lock_mode="read_only" if change in ("locked_code", "expired_code") else "",
        lock_until=datetime(2001, 1, 1) if change == "expired_code" else None,
    )
    # The fresh search and a continued one read different projections.
    world.heads[key] = {k: v for k, v in full.items() if k in reads._GUIDANCE_COLUMNS}
    links = [
        {
            "code_namespace": "code",
            "state": "changed",
            "complete": 1,
            "path": "foo",
            "qualified_name": "bar",
        }
    ]

    async def read(input: Any, hits: list[Any], scope: Any) -> Any:
        return (
            [
                dict(full, links=links, sha=full["content_sha256"])
                if hit.memory_key == key
                else None
                for hit in hits
            ],
            {"code"},
            {},
        )

    async def code_states(org: str, rows: list[Any]) -> list[str]:
        return [
            code_link_reads.guidance_link_state(links, {"code"})
            if row.get("content_sha256") == full["content_sha256"]
            else "unlinked"
            for row in rows
        ]

    monkeypatch.setattr(code_link_reads, "_annotation_reads", read)
    monkeypatch.setattr(guidance, "guidance_code_states", code_states)


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize(
    "change",
    [
        "held",
        "already_held",
        "upstream",
        "code",
        "held_code",
        "locked_code",
        "expired_code",
        "disabled_code",
        "verified_code",
    ],
)
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("explain", [False, True])
@pytest.mark.parametrize("passage", [False, True])
async def test_a_saved_answer_rechecks_the_named_fact_beside_its_peers(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    mixed: bool,
    explain: bool,
    passage: bool,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search
    from server.memory.app.search import output
    from server.memory.app.upstream import RowNotes

    monkeypatch.setattr(parked, "get_client", search_pages.get_client)
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", -1.0)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.5)
    key = "accounts/review"
    _verified_path(world, key)
    (hit,) = world.hits_by_ns["ns"]
    hit = replace(hit, version=2, source_class="asserted")
    world.heads[key].update(version=2, source_class="asserted", pinned=change == "held_code")
    if passage:
        hit = replace(hit, chunk=("a", "-", 1, "b" * 64), score_components={"folded_lift": 1.0})
    if change == "verified_code":
        world.heads[key].update(verified_by="human:reviewer", verified_sha256=b"a" * 64)
    elif change.endswith("code"):
        hit = replace(hit, verified=False)
        world.heads[key].update(verified_by="", verified_sha256="")
    world.hits_by_ns["ns"] = [hit]
    if mixed:
        _hold(world, guide=(HERE,))
        (guide,) = world.hits_by_ns["ns"]
        world.hits_by_ns["ns"] = [
            replace(guide, status="active", content_sha256="b" * 64, source_class="asserted"),
            replace(hit, rank_score=0.41, distance=0.59),
        ]
        world.heads["guide"] = {"content_sha256": "b" * 64, "source_class": "asserted"}
    asked = SearchInput(
        org="o",
        namespace="ns",
        query=key,
        top_k=2 if mixed else 1,
        sections=["memory"],
        namespace_scope="this",
        explain=explain,
    )
    held = change in ("held", "already_held")
    changed = change == "already_held"

    async def notes(org: str, refs: Any, **kw: Any) -> dict[Any, RowNotes]:
        update = SimpleNamespace(
            edge=SimpleNamespace(to_key="observations"),
            changed_at=datetime(2025, 1, 1),
            kind="revised",
        )
        note = SimpleNamespace(changes=(update,))
        return {
            ref: RowNotes("changed", (note,), held=held)
            for ref in refs
            if ref.memory_key == key and changed and not change.endswith("code")
        }

    monkeypatch.setattr(output, "notes_for_rows", notes)
    first = await handle_search(asked)
    assert {hit.memory_key for hit in first._memory_hits} == ({key, "guide"} if mixed else {key})
    cut = await parked.park(
        op="search.query", auth=None, input=asked, result=first, kept=0, dropped=asked.top_k
    )
    assert cut
    changed = True
    if change.endswith("code"):
        _change_after_first_page(world, monkeypatch, key, change)
    fresh = await handle_search(asked)
    again = await handle_search(SearchInput.model_validate(cut.arguments))
    assert [hit.memory_key for hit in again._memory_hits] == [
        hit.memory_key for hit in fresh._memory_hits
    ]
    if held:
        assert any(hit.memory_key == key and hit.upstream_changed for hit in again._memory_hits)
    if change in ("held_code", "locked_code", "disabled_code", "verified_code"):
        assert any(
            hit.memory_key == key and hit.code_state == "changed" for hit in again._memory_hits
        )
    if mixed and change in ("code", "expired_code", "upstream"):
        assert [hit.memory_key for hit in again._memory_hits] == ["guide"]


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("k", [1, 2, 3])
@pytest.mark.parametrize("score", [0.12, 0.95])
@pytest.mark.parametrize("setting", ["exclude_tags", "demote_tags"])
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("rejected", ["", "digest", "postgres"])
async def test_a_replacement_also_checks_the_current_tags(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    k: int,
    score: float,
    setting: str,
    changed: bool,
    rejected: str,
) -> None:
    key = "accounts/review"
    if rejected == "postgres":
        _stale_key(monkeypatch, key)
    _hold(world, **{"guide": (HERE,), "other": (HERE,), key: (HERE,)})
    guide, other, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(
            guide, status="active", content_sha256="d" * 64, content_excerpt="Review the receipts"
        ),
        replace(
            other, status="active", content_sha256="b" * 64, content_excerpt="Read the journal"
        ),
        replace(
            named, status="active", content_sha256="a" * 64, distance=1 - score, rank_score=score
        ),
    ]
    world.heads.update(
        {
            "guide": {
                "tags": [HERE, "noise"],
                "version": 2,
                "content_sha256": ("e" if changed else "d") * 64,
            },
            "other": {"content_sha256": "b" * 64},
            key: {"version": 2, "content_sha256": ("c" if rejected == "digest" else "a") * 64},
        }
    )
    expected = ["other"] if rejected else [key, "other"]
    if not changed and setting == "demote_tags":
        expected.append("guide")
    asked = _asked(query=key, top_k=k, paging=True, **{setting: ["noise"]})
    out = await handler.handle_memory_search_op(asked)
    seen = _keys(out)
    assert seen[:1] == expected[:1]
    while out.next_page:
        out = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=k))
        seen += _keys(out)
        assert len(seen) <= len(expected)
    assert seen == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("mode", ["drop", "ids_only", "readmit"])
@pytest.mark.parametrize("cut", [0, 1, 2])
@pytest.mark.parametrize("explain", [False, True])
@pytest.mark.parametrize("similarity", [0.10, 0.0])
async def test_a_demoted_name_loses_its_floor_exemption(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    cut: int,
    explain: bool,
    similarity: float,
) -> None:
    monkeypatch.setattr(settings, "memory_search_min_similarity", 0.25)
    key = "accounts/review"
    _hold(world, **{key: (HERE,)})
    (match,) = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(
            match,
            status="active",
            content_sha256="a" * 64,
            distance=1 - similarity,
            rank_score=similarity,
        )
    ]
    world.heads[key] = {"content_sha256": "a" * 64}
    asked = _asked(query=key, top_k=1, demote_tags=["noise"], floor_mode=mode, explain=explain)
    for _ in range(cut):
        before = await handler.handle_memory_search_op(asked)
        assert _keys(before) == [key]
        assert before.results[0].content_excerpt == match.content_excerpt
        assert "named_floor" not in before.results[0].model_dump()
        park = search_pages.memory_search_parker(before, None, asked)
        call = await park([before.results[0].model_dump()], 0)
        assert call is not None
        asked = _asked(page=str(call.arguments["page"]), top_k=1, query="continue")
    world.heads[key].update(version=2, tags=[HERE, "noise"])
    out = await handler.handle_memory_search_op(asked)
    if mode == "drop" or not similarity:
        assert _keys(out) == []
    else:
        assert _keys(out) == [key]
        (hit,) = out.results
        assert not hit.score_components.get("named_match")
        assert hit.score_components.get("below_floor")
        assert hit.content_excerpt == ("" if mode == "ids_only" else match.content_excerpt)
    assert not out.next_page


@pytest.mark.parametrize("mode", ["drop", "ids_only", "readmit"])
@pytest.mark.parametrize("similarity", [0.10, 0.0])
@pytest.mark.parametrize("rejected", ["noise", "changed"])
@pytest.mark.parametrize("size", [1, 2])
async def test_a_refill_after_losing_a_name_supplies_confidence_and_evidence(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    similarity: float,
    rejected: str,
    size: int,
) -> None:
    _support_for_guide(monkeypatch)
    monkeypatch.setattr(settings, "memory_search_min_similarity", 0.20)
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "second": (HERE,), "guide": (HERE,)})
    match, second, guide = world.hits_by_ns["ns"]
    rows = [
        replace(
            match,
            status="active",
            content_sha256="a" * 64,
            distance=1 - similarity,
            rank_score=similarity,
        )
    ]
    if size == 2:
        rows.append(
            replace(
                second, status="active", content_sha256="c" * 64, distance=0.74, rank_score=0.94
            )
        )
    rows.append(
        replace(
            guide,
            status="active",
            content_sha256="b" * 64,
            distance=0.16,
            rank_score=0.84,
            content_excerpt="Check the daily receipts.",
        )
    )
    world.hits_by_ns["ns"] = rows
    world.heads[key] = (
        {"version": 2, "content_sha256": "a" * 64, "tags": [HERE, "noise"]}
        if rejected == "noise"
        else {"version": 2, "content_sha256": "d" * 64}
    )
    world.heads["second"] = {"version": 2, "content_sha256": "c" * 64, "tags": [HERE, "noise"]}
    world.heads["guide"] = {"content_sha256": "b" * 64}
    out = await handler.handle_memory_search_op(
        _asked(query=key, top_k=size, demote_tags=["noise"], floor_mode=mode)
    )
    assert _keys(out) == ["guide", "second"][:size]
    assert not out.abstain, out.calibration_explanation
    assert "top_similarity=0.84" in out.calibration_explanation
    assert "evidence_support=4" in out.calibration_explanation


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("size", [1, 2, 3, 4])
async def test_a_tie_between_demoted_names_keeps_the_same_order_for_every_page_size(
    world: SimpleNamespace, size: int
) -> None:
    _hold(world, n1=(HERE,), n2=(HERE,), n3=(HERE,), guide=(HERE,))
    rows = []
    for digest, hit in zip("abcd", world.hits_by_ns["ns"], strict=True):
        named = hit.memory_key != "guide"
        score = 0.8 if named else 0.74
        row = replace(
            hit,
            status="active",
            content_sha256=digest * 64,
            content_excerpt=f"AccountSweep {hit.memory_key}" if named else "Guide",
            distance=1 - score,
            rank_score=score,
        )
        rows.append(row)
        world.heads[hit.memory_key] = {
            "version": 2,
            "content_sha256": row.content_sha256,
            "tags": [HERE, "noise"],
        }
    world.hits_by_ns["ns"] = rows
    out = await handler.handle_memory_search_op(
        _asked(
            query="AccountSweep",
            top_k=size,
            demote_tags=["noise"],
            key_match_mode="always",
            retrieval_budget="deep",
            paging=True,
        )
    )
    seen = _keys(out)
    while out.next_page:
        assert len(seen) < len(rows)
        out = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=size))
        seen.extend(_keys(out))
    assert seen == ["n1", "n2", "n3", "guide"]


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("size", [1, 2, 3])
@pytest.mark.parametrize("similarity", [0.34, 0.62, 0.86, 0.99])
@pytest.mark.parametrize("places", [0, 3])
async def test_equally_demoted_names_and_guides_keep_their_rank_across_pages(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    size: int,
    similarity: float,
    places: int,
) -> None:
    monkeypatch.setattr(settings, "memory_search_code_changed_places", places)
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE,), "note": (HERE,)})
    scores = {key: similarity, "guide": 0.93, "note": 0.76}
    rows = []
    for digest, hit in zip("abc", world.hits_by_ns["ns"], strict=True):
        score = scores[hit.memory_key]
        row = replace(
            hit, status="active", content_sha256=digest * 64, distance=1 - score, rank_score=score
        )
        rows.append(row)
        world.heads[hit.memory_key] = {
            "version": 2,
            "content_sha256": row.content_sha256,
            "tags": [HERE, "noise"],
        }
    world.hits_by_ns["ns"] = sorted(rows, key=lambda hit: hit.rank_score, reverse=True)
    out = await handler.handle_memory_search_op(
        _asked(
            query=key,
            top_k=size,
            demote_tags=["noise"],
            key_match_mode="always",
            retrieval_budget="deep",
            paging=True,
        )
    )
    expected = sorted(scores, key=scores.__getitem__, reverse=True)
    assert _keys(out) == expected[:size]
    seen = _keys(out)
    while out.next_page:
        assert len(seen) < len(expected)
        out = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=size))
        assert out.results
        seen.extend(_keys(out))
    assert seen == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("size", [1, 2])
@pytest.mark.parametrize("mode", ["drop", "ids_only", "readmit"])
@pytest.mark.parametrize("similarity", [0.10, 0.26])
async def test_a_demoted_name_cannot_force_abstention(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, size: int, mode: str, similarity: float
) -> None:
    monkeypatch.setattr(settings, "memory_search_min_similarity", 0.20)
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE,)})
    match, guide = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(
            match,
            status="active",
            content_sha256="a" * 64,
            distance=1 - similarity,
            rank_score=similarity,
        ),
        replace(
            guide,
            status="active",
            content_sha256="b" * 64,
            content_excerpt="Check the daily receipts.",
        ),
    ]
    world.heads[key] = {"content_sha256": "a" * 64, "version": 2, "tags": [HERE, "noise"]}
    world.heads["guide"] = {"content_sha256": "b" * 64}
    asked = _asked(query=key, top_k=size, demote_tags=["noise"], floor_mode=mode, paging=True)
    out = await handler.handle_memory_search_op(asked)
    rejected = similarity < 0.2 and mode == "drop"
    expected = ["guide"] if rejected else ["guide", key]
    assert _keys(out) == expected[:size]
    assert not out.abstain, out.abstain_reason
    assert not out.abstain_code
    assert out.retrieval_risk == "low"
    if len(expected) > size:
        assert out.next_page
        out = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=size))
        assert _keys(out) == [key]
    assert not out.next_page
    if not rejected:
        hit = out.results[-1]
        assert bool(hit.score_components.get("below_floor")) == (similarity < 0.20)
        assert bool(hit.content_excerpt) == (similarity >= 0.20 or mode != "ids_only")


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("size", [1, 2])
@pytest.mark.parametrize("guide", [True, False])
@pytest.mark.parametrize("similarity", [0.9, 0.62])
async def test_a_tag_change_demotes_a_named_result_without_hiding_it(
    world: SimpleNamespace, size: int, guide: bool, similarity: float
) -> None:
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE,)})
    match, other = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(
            match,
            status="active",
            content_sha256="a" * 64,
            distance=1 - similarity,
            rank_score=similarity,
        )
    ]
    world.heads[key] = {"version": 2, "content_sha256": "a" * 64, "tags": [HERE, "noise"]}
    if guide:
        world.hits_by_ns["ns"].append(
            replace(
                other,
                status="active",
                content_sha256="d" * 64,
                content_excerpt="Check the receipt.",
            )
        )
        world.heads["guide"] = {"content_sha256": "d" * 64}
    asked = _asked(query=key, top_k=size, paging=True, demote_tags=["noise"])
    out = await handler.handle_memory_search_op(asked)
    expected = ["guide", key] if guide else [key]
    assert _keys(out) == expected[:size]
    if len(expected) > size:
        assert out.next_page
        out = await handler.handle_memory_search_op(_asked(page=out.next_page, top_k=size))
        assert _keys(out) == [key]
    assert not out.next_page
    hit = out.results[-1]
    assert not hit.score_components.get("named_match")
    assert not hit.score_components.get("identifier_lift")
    assert hit.rank_score == pytest.approx(similarity)


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("query", ["accounts/review", "AccountSweep", "needs the payment report"])
@pytest.mark.parametrize("change", ["demote", "exclude", "require", "every", "soft", "other"])
@pytest.mark.parametrize("phase", ["fresh", "cut", "again"])
@pytest.mark.parametrize("reindexed", [False, True])
async def test_a_named_result_still_needs_its_tags_at_the_head(
    world: SimpleNamespace, query: str, change: str, phase: str, reindexed: bool
) -> None:
    key = "accounts/review"
    _hold(world, guide=(HERE, "keep"))
    (guide,) = world.hits_by_ns["ns"]
    text = _verified_path(world, key)
    (match,) = world.hits_by_ns["ns"]
    if reindexed:
        match = replace(match, version=3)
        world.heads[key].update(version=2, tags=[HERE, "keep"])
    world.hits_by_ns["ns"] = [
        replace(
            guide,
            status="active",
            content_sha256="d" * 64,
            content_excerpt="Check the daily receipts.",
        ),
        replace(
            match,
            status="active",
            content_excerpt=text,
            rank_score=0.62,
            distance=0.38,
            tags=[HERE, "keep"],
        ),
    ]
    world.heads["guide"] = {"content_sha256": "d" * 64}
    options: dict[str, Any] = {
        "demote": {"demote_tags": ["noise"]},
        "exclude": {"exclude_tags": ["noise"]},
        "require": {"tags": ["keep"]},
        "every": {"tags": [HERE, "keep"], "tags_every": True},
        "soft": {"tags": ["keep"], "tags_soft": True},
        "other": {"exclude_tags": ["other"]},
    }[change]
    asked = _asked(query=query, top_k=1, **options)
    for _ in range({"fresh": 0, "cut": 1, "again": 2}[phase]):
        before = await handler.handle_memory_search_op(asked)
        assert _keys(before) == [key]
        park = search_pages.memory_search_parker(before, None, asked)
        call = await park([before.results[0].model_dump()], 0)
        assert call is not None
        asked = _asked(page=str(call.arguments["page"]), top_k=1, query="continue")
    world.heads[key].update(version=4 if reindexed else 2, tags=[HERE, "noise"])
    final = await handler.handle_memory_search_op(asked)
    eligible = change in ("other", "soft") or (change == "demote" and phase != "fresh")
    assert _keys(final) == ([key] if eligible else ["guide"] if phase == "fresh" else [])
    if change == "demote":
        assert all(not hit.score_components.get("named_match") for hit in final.results)


@pytest.mark.parametrize("edit", ["different", "same", "absent", "same_version", "later"])
@pytest.mark.parametrize("bodies", ["source", "unit"])
async def test_a_verified_phrase_never_lends_its_place_to_another_body(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, edit: str, bodies: str
) -> None:
    from server.memory.app.search import payload

    key = "accounts/review"
    text = _verified_path(world, key)
    (fact,) = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [replace(fact, source_class="asserted")]
    world.heads[key]["source_class"] = "asserted"

    async def read(*args: Any, **kw: Any) -> list[Any]:
        if edit == "absent":
            return []
        changed = edit in ("different", "same_version")
        return [
            SimpleNamespace(
                memory_key=key,
                value="Unrelated text" if changed else text + " Also check the time.",
                version=2 if edit in ("different", "later") else 1,
                content_sha256=("b" if changed else "a") * 64,
            )
        ]

    sources: list[str] = []

    async def passages(hits: list[Any], input: Any) -> dict[Any, Any]:
        sources.extend(hit.memory_key for hit in hits)
        return {
            payload.memory_name(h, input.namespace): payload._Passage(
                h.memory_key, "The source passage.", (0, 0), "external", False
            )
            for h in hits
        }

    monkeypatch.setattr(store, "get_many_by_keys", read)
    monkeypatch.setattr(payload, "note_row", lambda row: None)
    monkeypatch.setattr(payload, "_source_passages", passages)
    out = await handler.handle_memory_search_op(
        _asked(query="AccountSweep", top_k=1, bodies=bodies)
    )
    (hit,) = out.results
    served_source = bodies == "source" and edit == "same"
    assert hit.score_components.get("named_match")
    if served_source:
        assert not hit.verified and hit.source_class == "external"
    else:
        assert hit.verified and hit.source_class == "asserted"
    expected = text + " Also check the time." if bodies == "unit" else "The source passage."
    assert hit.content_excerpt == (expected if edit == "same" else text)
    assert out.bodies_returned == int(edit == "same")
    assert bool(sources) == served_source


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("changed", ["disputed", "unverified"])
@pytest.mark.parametrize(
    "original", ["accounts/review", "AccountSweep", "needs the payment report"]
)
@pytest.mark.parametrize("explain", [True, False])
@pytest.mark.parametrize("cut", [False, True])
async def test_a_parked_match_uses_the_original_query_and_current_status(
    world: SimpleNamespace, changed: str, original: str, explain: bool, cut: bool
) -> None:
    import json

    key = "accounts/review"
    _verified_path(world, key)
    out = await handler.handle_memory_search_op(_asked(query=original, top_k=1, explain=explain))
    assert out.results[0].verified and out.results[0].score_components.get("named_match")
    saved = search_pages.encode_page(
        query=original,
        top_k=1,
        candidates_total=1,
        tail=out.results,
        namespaces_searched=["ns"],
        namespaces_skipped=[],
    )
    blob = search_pages.page_blob_key(saved)
    # A reply cut on an existing page must keep the search that earned the match,
    # even when the caller continued with the exact key or a different query.
    next_handle = ""
    if cut:
        asked = _asked(
            query="continue" if original == key else key, page=search_pages.make_handle(blob, 0)
        )
        asked._parked = (blob, 0, json.loads(saved))
        before = await handler.handle_memory_search_op(asked)
        assert _keys(before) == [key]
        park = search_pages.memory_search_parker(before, None, asked)
        call = await park([before.results[0].model_dump()], 0)
        assert call is not None
        next_handle = str(call.arguments["page"])
    if changed == "disputed":
        world.heads[key].update(version=2, status="conflicted")
    else:
        world.heads[key].update(version=2, verified_by="", verified_sha256="")
    for query in [original, "continue", key]:
        asked = _asked(page=next_handle or search_pages.make_handle(blob, 0), query=query)
        if not cut:
            asked._parked = (blob, 0, json.loads(saved))
        page = await handler.handle_memory_search_op(asked)
        assert page._page_query == original
        if changed == "disputed":
            assert [h.status for h in page.results] == (
                [] if original == "needs the payment report" else ["conflicted"]
            )
        else:
            assert _keys(page) == ([key] if original == key else [])
            assert all(not h.verified for h in page.results)


@pytest.mark.parametrize(
    "original", ["accounts/review", "AccountSweep", "needs the payment report"]
)
@pytest.mark.parametrize("edit", ["unverified", "disputed"])
async def test_a_unified_search_cut_preserves_the_match_despite_a_new_query(
    world: SimpleNamespace, original: str, edit: str
) -> None:
    from server.memory.app.loom_search import parked

    key = "accounts/review"
    _verified_path(world, key)
    first = await handler.handle_memory_search_op(_asked(query=original, top_k=1))
    (hit,) = first.results
    assert "named_basis" not in hit.model_dump()
    row = search_pages.parked_row(hit)
    if edit == "unverified":
        world.heads[key].update(version=2, verified_by="", verified_sha256="")
    else:
        world.heads[key].update(version=2, status="conflicted")
    plan = await search_plan(
        org="o", namespace="ns", query="continue" if original == key else key, top_k=1
    )
    served, _ = await parked._serve_memory(plan.input, {}, [(0, {"row": row})])
    if edit == "unverified":
        assert [h.memory_key for _, h in served] == ([key] if original == key else [])
        assert all(not h.verified for _, h in served)
    else:
        assert [h.status for _, h in served] == (
            [] if original == "needs the payment report" else ["conflicted"]
        )


@pytest.mark.parametrize(
    "symbol",
    [
        "AccountSweep2",
        "HTTPError42",
        "CPUAlert2",
        "HTTP_FETCH_FAILURE2",
        "HTTP5xx",
        "API2Failure",
        "IO2Failed",
        "api2Failure",
    ],
)
@pytest.mark.parametrize("variant", ["exact", "case", "longer", "suffix"])
@pytest.mark.parametrize("floor", [0.0, 0.40])
async def test_a_symbol_with_a_digit_pins_only_a_whole_match(
    world: SimpleNamespace, symbol: str, variant: str, floor: float
) -> None:
    name = {"case": symbol.lower(), "longer": symbol + "Extra", "suffix": symbol + "_dev"}.get(
        variant, symbol
    )
    _hold(world, guide=(HERE,), match=(HERE,))
    guide, hit = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, status="active"),
        replace(
            hit, status="active", content_excerpt=f"Read {name}.", distance=0.54, rank_score=0.46
        ),
    ]
    for k in (1, 2):
        result = await _order(query=symbol, top_k=k, min_similarity=floor)
        assert result[0] == ("match" if variant == "exact" else "guide")


@pytest.mark.parametrize("key", ["tracker/INC381947", "accounts/review"])
@pytest.mark.parametrize(
    ("score", "demote", "expected"),
    [(0.12, False, "guide"), (0.61, False, "key"), (0.61, True, "guide")],
)
async def test_a_path_respects_the_chosen_floor_before_the_last_slot(
    world: SimpleNamespace,
    key: str,
    monkeypatch: pytest.MonkeyPatch,
    score: float,
    demote: bool,
    expected: str,
) -> None:
    _path_match(world, monkeypatch, key, score)
    for k in (1, 2):
        answers = await _order(
            query=key,
            top_k=k,
            min_similarity=0.60,
            floor_mode="drop",
            demote_tags=["noise"] if demote else [],
        )
        assert answers[:1] == [key if expected == "key" else expected]


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize(("similarity", "expected"), [(0.37, "guide"), (0.385, "a/b")])
async def test_a_near_tie_by_key_waits_for_the_precision_check(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, similarity: float, expected: str
) -> None:
    from server.memory.app.search import key_match

    key = "a/b"
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.38)
    _hold(world, **{"guide": (HERE,), key: (HERE,)})
    guide, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, status="active", distance=0.61, rank_score=0.39),
        replace(named, status="active", distance=1.0 - similarity, rank_score=similarity),
    ]

    async def read(*_: Any) -> list[dict[str, Any]]:
        return [
            {
                "memory_key": key,
                "agent": "a",
                "user_id": "-",
                "session_id": "-",
                "version": 1,
                "status": "active",
                "similarity": similarity,
                "tags": [HERE],
            }
        ]

    monkeypatch.setattr(key_match, "_named_rows", read)
    for k in (1, 2):
        assert await _leading_answer(key, k) == expected


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("match", ["path", "symbol"])
@pytest.mark.parametrize("first", ["removed", "changed"])
@pytest.mark.parametrize("places", [1, 3])
async def test_a_second_named_fact_cannot_hide_a_current_answer_past_the_window(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, match: str, first: str, places: int
) -> None:
    monkeypatch.setattr(settings, "memory_search_code_changed_places", places)
    _hold(world, guide=(HERE,), other=(HERE,), next=(HERE,))
    guide, old, second = world.hits_by_ns["ns"]
    query = "accounts/review" if match == "path" else "AccountSweep"
    text = "Check the regional payment journal before restarting the service. (#guide)"

    def candidate(
        row: SearchHit, key: str, session: str, similarity: float, excerpt: str
    ) -> SearchHit:
        return replace(
            row,
            status="active",
            memory_key=key,
            content_excerpt=excerpt,
            distance=1 - similarity,
            rank_score=similarity,
            identity=("a", "-", session),
            session_id=session,
        )

    one = query if match == "path" else "other"
    two = query if match == "path" else "guide"
    world.hits_by_ns["ns"] = [
        candidate(guide, "guide", "valid", 0.9, text),
        candidate(
            old, one, "old", 0.68, "When AccountSweep fires notify the service operator. (#other)"
        ),
        candidate(
            second,
            two,
            "removed",
            0.61,
            text if match == "path" else "AccountSweep needs more investigation. (#guide)",
        ),
    ]
    world.heads["a", "-", "removed", two] = {"status": "rejected"}
    if first == "removed":
        world.heads["a", "-", "old", one] = {"status": "rejected"}
    else:
        _changed_code(monkeypatch, one)
    for k in (1, 2):
        plan = await search_plan(org="o", namespace="ns", query=query, top_k=k)
        for out in (
            await handle_memory_search(fanout._memory_input(plan)),
            await handler.handle_memory_search_op(
                _asked(query=query, top_k=k, paging=True, quality_filter=True)
            ),
        ):
            assert [(r.memory_key, r.session_id) for r in out.results[:1]] == [("guide", "valid")]
            if first == "removed":
                assert not out.next_page
                assert not out.abstain
        assert await _leading_answer(query, k) == "guide"


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("rejected", [False, True])
@pytest.mark.parametrize("k", [1, 2])
async def test_a_name_and_an_overlapping_guide_take_one_seat_across_pages(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, rejected: bool, k: int
) -> None:
    key = "accounts/review"
    _hold(world, **{"guide": (HERE,), "other": (HERE,), "open": (HERE,), key: (HERE,)})
    guide, other, more, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, status="active", content_excerpt="Checking the regional payment journal."),
        replace(other, status="active", content_excerpt="Trace the inbound requests for errors."),
        replace(more, status="active", content_excerpt="Contact the account lead if unresolved."),
        replace(
            named,
            status="active",
            distance=0.32,
            rank_score=0.68,
            content_excerpt="AccountSweep requires checking the regional payment journal.",
        ),
    ]
    if rejected:
        world.heads[key] = {"status": "rejected"}
    credited: list[list[str]] = []

    async def touch(ctx: Any, decision: Any) -> None:
        credited.append(sorted(h.memory_key for h in ctx.final_hits))

    monkeypatch.setattr(handler, "_schedule_auto_touch", touch)
    asked = _asked(query=key, top_k=k, paging=True, quality_filter=True)
    out = await handler.handle_memory_search_op(asked)
    keys = ["guide" if rejected else key, "other", "open"]
    assert _keys(out) == keys[:k]
    assert credited == [sorted(keys[:k])]
    seen = _keys(out)
    while out.next_page:
        out = await handler.handle_memory_search_op(_asked(page=out.next_page))
        seen += _keys(out)
        assert len(seen) <= len(keys)
    assert seen == keys


def _changed_code(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    from server.memory.app import code_link_reads

    async def annotate(input: Any, hits: list[Any]) -> list[Any]:
        for h in hits:
            h._code_ranked_down = h.memory_key == key
        return []

    monkeypatch.setattr(code_link_reads, "annotate_hits", annotate)


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("places", [0, 3])
@pytest.mark.parametrize("score", [0.12, 0.32, 0.65])
@pytest.mark.parametrize("floor", [-1.0, 0.38])
async def test_a_stale_exemption_cannot_leave_the_unified_answer_empty(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, places: int, score: float, floor: float
) -> None:
    monkeypatch.setattr(settings, "memory_search_code_changed_places", places)
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", floor)
    key = "accounts/review"
    _hold(world, **{"guide": (HERE,), key: (HERE,)})
    guide, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, status="active"),
        replace(named, status="active", distance=1.0 - score, rank_score=score),
    ]
    _changed_code(monkeypatch, key)
    # Disabling rank movement still keeps a strong stale match in place.
    from server.memory.app.loom_search.answer_first import precision_floor

    expected = "guide" if places or score < precision_floor() else key
    for k in (1, 2):
        assert await _leading_answer(key, k) == expected
    if not places:
        assert await _order(query=key, top_k=1) == [key]


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("floor", [-1.0, 0.38])
async def test_a_stale_named_fact_cannot_give_way_to_a_row_the_answer_will_drop(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, floor: float
) -> None:
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", floor)
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE,)})
    named, guide = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(named, status="active", distance=0.35, rank_score=0.65),
        replace(guide, status="active", distance=0.69, rank_score=0.31),
    ]

    _changed_code(monkeypatch, key)
    for k in (1, 2):
        assert await _leading_answer(key, k) == key


@pytest.mark.usefixtures("pages")
async def test_a_ticket_reference_cannot_take_a_missing_keys_exemption(
    world: SimpleNamespace,
) -> None:
    _hold(world, guide=(HERE,), reference=(HERE,))
    guide, reference = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, status="active"),
        replace(
            reference,
            status="active",
            distance=0.69,
            rank_score=0.31,
            content_excerpt="Read ticket INC381947.",
        ),
    ]
    assert await _leading_answer("tracker/INC381947", 1) == "guide"


@pytest.mark.parametrize("k", [1, 2])
async def test_a_tag_demotion_also_applies_to_replacements_for_a_named_fact(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, k: int
) -> None:
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE, "noise")})
    named, guide = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(named, status="active", distance=0.35, rank_score=0.65),
        replace(guide, status="active", distance=0.12, rank_score=-999.12),
    ]

    _changed_code(monkeypatch, key)
    assert (await _order(query=key, top_k=k, demote_tags=["noise"]))[0] == key


@pytest.mark.parametrize("k", [1, 2])
async def test_a_demoted_key_outside_the_pool_stays_below_a_clean_fact(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, k: int
) -> None:
    from server.memory.app.search import key_match

    key = "a/b"
    monkeypatch.setattr(settings, "memory_search_asserted_boost_scale", 0.03)
    _hold(world, guide=(HERE,))
    (guide,) = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, status="active", source_class="derived", distance=0.45, rank_score=0.55)
    ]

    async def read(*_: Any) -> list[dict[str, Any]]:
        return [
            {
                "memory_key": key,
                "agent": "a",
                "user_id": "-",
                "session_id": "-",
                "version": 1,
                "source_class": "asserted",
                "content_excerpt": "Keep the old journal.",
                "similarity": 0.99,
                "status": "active",
                "tags": [HERE, "noise"],
            }
        ]

    async def heads(keys: Any) -> dict[Any, Any]:
        return {
            k: {
                "version": 1,
                "status": "active",
                "tags": [HERE, "noise"] if k[-1] == key else [HERE],
            }
            for k in keys
        }

    monkeypatch.setattr(key_match, "_named_rows", read)
    patch_handler_name(monkeypatch, "guidance_heads", heads)
    patch_handler_name(monkeypatch, "judged_heads", heads)
    out = await handler.handle_memory_search_op(_asked(query=key, top_k=k, demote_tags=["noise"]))
    assert _keys(out) == ["guide", key][:k]
    if k == 2:
        assert out.results[1].rank_score < -990


@pytest.mark.parametrize("k", [1, 2, 3])
async def test_a_stale_key_does_not_lift_an_intervening_demoted_hit(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, k: int
) -> None:
    key = "accounts/review"
    _hold(world, **{key: (HERE,), "guide": (HERE,), "other": (HERE,)})
    named, guide, other = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(named, status="active", distance=0.15, rank_score=0.85),
        replace(
            guide,
            status="active",
            content_sha256="d" * 64,
            content_excerpt="Read receipts",
            distance=0.25,
            rank_score=0.75,
        ),
        replace(
            other,
            status="active",
            content_excerpt="Check the journal",
            distance=0.35,
            rank_score=0.65,
        ),
    ]
    world.heads["guide"] = {"tags": [HERE, "noise"], "version": 2, "content_sha256": "d" * 64}
    _changed_code(monkeypatch, key)
    answers = await _order(query=key, top_k=k, demote_tags=["noise"])
    assert answers[:1] == ["other"]
    assert answers[:2] == ["other", key][:k]


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("k", [1, 2, 3])
async def test_a_stale_key_must_keep_a_qualifying_answer_ahead_of_a_weak_guide(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, k: int
) -> None:
    key = "accounts/review"
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.38)
    _hold(world, **{key: (HERE,), "guide": (HERE,), "other": (HERE,)})
    named, guide, other = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(named, status="active", distance=0.15, rank_score=0.85),
        replace(
            guide, status="active", content_excerpt="Read receipts", distance=0.69, rank_score=0.75
        ),
        replace(
            other,
            status="active",
            content_excerpt="Check the journal",
            distance=0.35,
            rank_score=0.65,
        ),
    ]
    _changed_code(monkeypatch, key)
    assert await _leading_answer(key, k) == "other"


async def test_a_weak_key_keeps_the_repositorys_stronger_decision(
    world: SimpleNamespace,
) -> None:
    from server.memory.app.loom_search.repo_decisions import search_repo_decisions

    key = "accounts/review"
    _hold(world, **{"guide": (), key: ()})
    guide, named = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(guide, memory_type="decision", status="active"),
        replace(
            named,
            memory_type="decision",
            status="active",
            verified=True,
            distance=0.88,
            rank_score=0.12,
        ),
    ]
    response = await search_repo_decisions(_asked(namespace="home", query=key), "ns")
    assert isinstance(response, tuple)
    assert _keys(response[0])[0] == "guide"


async def test_facts_from_a_digest_do_not_displace_a_named_fact(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import ch

    key = "accounts/review"
    _hold(world, **{key: (HERE,)})
    (fact,) = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(fact, distance=0.88, rank_score=0.12, status="active", verified=True),
        replace(
            fact,
            source="summary",
            memory_key="summary:session",
            content_excerpt="Account history",
            identity=None,
            distance=0.5,
            rank_score=0.5,
        ),
    ]
    seen: list[str] = []

    class Store:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if params.get("sid") != "session":
                return []
            seen.append("guide")
            return [
                {
                    "agent": "a",
                    "user_id": "-",
                    "session_id": "session",
                    "memory_key": "guide",
                    "version": 1,
                    "similarity": 0.80,
                    "content_excerpt": "See accounts/review for the instructions.",
                }
            ]

    async def heads(keys: Any) -> dict[Any, Any]:
        return {k: {"version": 1, "status": "active", "tags": []} for k in keys}

    monkeypatch.setattr(ch, "get_client", Store)
    patch_handler_name(monkeypatch, "guidance_heads", heads)
    patch_handler_name(monkeypatch, "judged_heads", heads)
    out = await handler.handle_memory_search_op(_asked(query=key, top_k=1, search_mode="lexical"))
    assert seen == ["guide"]
    assert _keys(out) == [key]


async def test_the_most_mentioned_entity_cannot_displace_a_named_fact(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.search import ranking

    key = "accounts/review"
    names = ("reference", "second", "third", key)
    _hold(world, **dict.fromkeys(names, ()))
    world.hits_by_ns["ns"] = [
        replace(row, rank_score=score)
        for row, score in zip(world.hits_by_ns["ns"], (0.80, 0.76, 0.63, 0.10), strict=True)
    ]

    class Mentions:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [
                {"memory_key": name, "entities": [entity]}
                for name, entity in zip(
                    names, ("billing", "billing", "inventory", "plans"), strict=True
                )
                if name in params["keys"]
            ]

    monkeypatch.setattr(ranking, "get_client", Mentions)
    result = await handler.handle_memory_search_op(
        _asked(query=key, top_k=1, retrieval_budget="deep", mention_boost=0.03)
    )
    assert _keys(result) == [key]
    assert result.results[0].score_components["named_match"] == 1.0
    assert result.results[0].rank_score > 0.83


async def test_a_request_that_names_no_repository_moves_no_row_for_its_repository(
    world: SimpleNamespace,
) -> None:
    _hold(world, x=(ELSEWHERE,), y=(UNDECIDED,), a=())
    set_request_repo("")
    assert await _order() == ["x", "a", "y"]
    # a hook names every repository its checkout answers to: a fork's upstream too
    set_request_repo(HERE)
    set_request_repos(f"{HERE},{ELSEWHERE}")
    assert await _order() == ["x", "a", "y"]


@pytest.mark.parametrize("named", ["lineage", "conversation", "session"])
async def test_the_callers_own_session_keeps_its_memories_in_place(
    world: SimpleNamespace, named: str
) -> None:
    _hold(world, x=(SESSION,), a=(), b=())
    if named == "lineage":
        set_request_lineage("s-writer")
    asked = {"session_id": "s-writer"} if named == "session" else {}
    declared = {"conversation_id": "S-Writer"} if named == "conversation" else {}
    with invocation.bind(declared):
        assert await _order(**asked) == ["x", "a", "b"]
    set_request_lineage("s-other")
    assert await _order() == ["a", "b", "x"]


async def test_a_pin_that_only_the_head_read_shows_decides_a_row(world: SimpleNamespace) -> None:
    _hold(world, x=(UNDECIDED,), y=(UNDECIDED,), a=())
    world.heads["x"] = {"pinned": 1}
    assert await _order() == ["x", "a", "y"]


@pytest.mark.parametrize(
    ("head", "served"), [({"pinned": 1}, ["x", "a", "c"]), ({"status": "deleted"}, ["a", "c"])]
)
async def test_a_window_its_heads_settle_takes_no_row_in(
    world: SimpleNamespace, head: dict[str, Any], served: list[str]
) -> None:
    """`c` moves down for being refuted: past the window's own rows alone."""
    _hold(world, x=(UNDECIDED,), c=("kind-status:refuted",), a=(), b=(), d=(), e=())
    x, c, *settled = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [x, replace(c, memory_type="hypothesis"), *settled]
    world.heads["x"] = head
    assert await _order() == served


def test_a_search_that_asks_for_such_rows_ranks_them_as_any_other() -> None:
    assert rank_reasons([]) == rank_reasons(["team"]) == {"stage", "scope", "repository"}
    assert rank_reasons([], include_scoped=True) == {"stage", "repository"}
    for tag in (SESSION, "lineage:s-1", "branch:feat/x", "person:0123456789abcdef"):
        assert rank_reasons([tag]) == {"stage", "repository"}
    assert rank_reasons([UNDECIDED]) == {"scope", "repository"}
    assert rank_reasons([ELSEWHERE, "team"]) == {"stage", "scope"}


async def test_a_tag_filter_that_asks_for_undecided_rows_leaves_their_order(
    world: SimpleNamespace,
) -> None:
    _hold(world, x=(UNDECIDED,), y=(UNDECIDED, ELSEWHERE), z=(UNDECIDED,))
    assert await _order(tags=[UNDECIDED]) == ["x", "z", "y"]


@pytest.mark.parametrize("include_scoped", [False, True])
async def test_search_query_ranks_scoped_rows_lower_unless_it_includes_them(
    world: SimpleNamespace, include_scoped: bool
) -> None:
    _hold(world, x=(SESSION,), y=(ELSEWHERE,), settled=())
    plan = await search_plan(
        org="o", namespace="ns", query="what is the rule", include_scoped=include_scoped
    )
    out = await handle_memory_search(fanout._memory_input(plan))
    assert _keys(out) == (["x", "settled", "y"] if include_scoped else ["settled", "x", "y"])


@pytest.mark.usefixtures("pages")
async def test_a_settled_row_past_the_window_rises_and_the_cut_row_leads_the_next_page(
    world: SimpleNamespace,
) -> None:
    unsettled = {f"x{i}": (ELSEWHERE,) for i in range(6)}
    _hold(world, **unsettled, settled=())
    out = await handler.handle_memory_search_op(_asked(paging=True))
    assert _keys(out) == ["settled", "x0", "x1"]
    assert out.candidates_total == 7
    pages = []
    while out.next_page:
        out = await handler.handle_memory_search_op(_asked(page=out.next_page))
        pages += _keys(out)
    assert pages == ["x2", "x3", "x4", "x5"]  # every row once, none lost


async def test_a_filler_row_past_the_window_does_not_rise(world: SimpleNamespace) -> None:
    _hold(world, x=(UNDECIDED,), y=(UNDECIDED,), z=(UNDECIDED,), weak=())
    *strong, weak = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [*strong, replace(weak, distance=0.8)]
    assert await _order() == ["x", "y", "z"]


def _tier_reads_a(monkeypatch: pytest.MonkeyPatch, **writer: str) -> None:
    """The tiers read one row, `a`, with the identity columns of `writer`."""

    async def listed(identity: Any, **asked: Any) -> list[Any]:
        return [SimpleNamespace(memory_key="a", value="the whole of a", tags=[], **writer)]

    monkeypatch.setattr(store, "list_by_namespace", listed)


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("tier", ["recent_first", "anchor_first"])
@pytest.mark.parametrize("paging", [True, False])
async def test_a_held_tier_uses_the_addressed_namespace_for_the_key_limit(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tier: str, paging: bool
) -> None:
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 1)
    _hold(world, obsolete=(HERE,), spare=(HERE,), second=(HERE,), other=(HERE,), a=(HERE,))
    obsolete, spare, second, other, a = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = [
        replace(h, status="active", content_excerpt="AccountSweep handles " + h.content_excerpt)
        for h in (
            obsolete,
            spare,
            replace(second, memory_key="a", identity=("a", "-", "s2"), session_id="s2"),
            other,
            replace(a, identity=("a", "-", "s1"), session_id="s1"),
        )
    ]
    _tier_reads_a(monkeypatch, agent="a", user_id="-", session_id="s1")
    world.heads["obsolete"] = {"version": 2, "content_sha256": "changed"}
    out = await handler.handle_memory_search_op(
        _asked(
            query="AccountSweep",
            top_k=2,
            retrieval_budget="deep",
            key_match_mode="always",
            paging=paging,
            **{tier: 1},
        )
    )
    assert _keys(out) == ["a", "other"]


async def test_a_tier_row_is_not_served_again_from_the_ranked_tail(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tier's row of `a` names no namespace and holds another excerpt than its ranked one."""
    _hold(world, x=(ELSEWHERE,), y=(ELSEWHERE,), z=(), a=(), b=())
    _tier_reads_a(monkeypatch)
    assert await _order(recent_first=1) == ["a", "b", "x"]


@pytest.mark.usefixtures("pages")
@pytest.mark.parametrize("tags", [(), (ELSEWHERE,)], ids=["no-row-moves", "rows-move"])
@pytest.mark.parametrize("tier", ["recent_first", "anchor_first"])
async def test_a_tier_row_is_not_served_again_on_a_later_page(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tier: str, tags: tuple[str, ...]
) -> None:
    """Another session's row of the tier row's key is a memory of its own: it is served."""
    _hold(world, x=tags, y=tags, z=(), a=(), b=())
    rows = world.hits_by_ns["ns"]
    rows.append(replace(rows[3], identity=("a", "-", "s-2"), content_excerpt="another a"))
    _tier_reads_a(monkeypatch, agent="a", user_id="-", session_id="-")
    out = await handler.handle_memory_search_op(_asked(paging=True, **{tier: 1}))
    served = list(out.results)
    while out.next_page:
        out = await handler.handle_memory_search_op(_asked(page=out.next_page))
        served += out.results
    texts = [h.content_excerpt for h in served if h.memory_key == "a"]
    assert texts == ["the whole of a", "another a"]


@pytest.mark.usefixtures("pages")
async def test_the_session_cap_counts_a_tier_row_by_its_ranked_copy(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tier's hit names no session: `b`, of the session of `a`, does not rise beside it."""
    _hold(world, x=(ELSEWHERE,), y=(ELSEWHERE,), z=(), a=(), b=(), c=())
    *rest, a, b, c = world.hits_by_ns["ns"]
    world.hits_by_ns["ns"] = rest + [
        replace(h, identity=("a", "-", sid), session_id=sid)
        for h, sid in ((a, "s-1"), (b, "s-1"), (c, "s-2"))
    ]
    _tier_reads_a(monkeypatch, agent="a", user_id="-", session_id="s-1")
    capped = {"diversify": "session", "diversify_session_cap": 1}
    out = await handler.handle_memory_search_op(_asked(paging=True, recent_first=1, **capped))
    assert _keys(out) == ["a", "c", "x"]
    out = await handler.handle_memory_search_op(_asked(page=out.next_page))
    assert (_keys(out), out.next_page) == (["y", "b"], "")


async def test_recall_credit_goes_to_the_rows_served(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    credited: list[list[str]] = []

    async def touch(ctx: Any, decision: Any) -> None:
        credited.append(sorted(h.memory_key for h in ctx.final_hits))

    monkeypatch.setattr(handler, "_schedule_auto_touch", touch)
    _hold(world, x=(ELSEWHERE,), y=(ELSEWHERE,), a=())
    assert await _order(top_k=1) == ["a"]
    assert credited == [["a"]]


async def test_a_credited_search_reads_its_consumer_s_closers_beside_retrieval(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vector leg answers only once the closer read has started, so a pass that read
    the closer window after retrieval times out its vector leg."""
    import server.core.ch as ch_mod

    store_ch = ch_mod.get_client()
    reading = asyncio.Event()
    closer_reads: list[dict[str, Any]] = []
    credited: list[dict[str, list[str]]] = []

    class _Ledger:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            if sql != recall_credit._CLOSER_SQL:
                return await store_ch.query_all(sql, params)
            closer_reads.append(params or {})
            reading.set()
            return [{"seen": 1}]

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            return await store_ch.query_one(sql, params)

    search = retrieval.vector_search

    async def after_the_closer_read(q: Any, *, ch: Any = None) -> list[SearchHit]:
        await asyncio.wait_for(reading.wait(), 5)
        return await search(q, ch=ch)

    async def record(org: str, ns_keys: dict[str, list[str]], **kw: Any) -> int:
        credited.append(ns_keys)
        return 1

    ledger = _Ledger()
    monkeypatch.setattr(ch_mod, "get_client", lambda: ledger)
    monkeypatch.setattr(retrieval, "vector_search", after_the_closer_read)
    monkeypatch.setattr(usage, "record_usage_for_keys", record)
    _hold(world, guide=(HERE,))
    consumer.set_current_consumer("clickgap", SOURCE_SELF_REPORTED)
    try:
        out = await handler.handle_memory_search_op(_asked(auto_touch=True))
        await after_write.drain()
    finally:
        consumer.set_current_consumer("", "")
    assert _keys(out) == ["guide"]
    assert out.reinforcement == "credited"
    assert [r["consumer"] for r in closer_reads] == ["clickgap"]
    assert credited == [{"ns": ["guide"]}]


@pytest.mark.parametrize("held", [[], ["a"]])
async def test_a_computed_row_takes_no_recall_credit(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, held: list[str]
) -> None:
    decided: list[str] = []
    credited: list[list[str]] = []

    async def count(ctx: Any) -> dict[str, Any]:
        return {"op": "count", "count": 2}

    async def decide(input: MemorySearchInput) -> SimpleNamespace:
        decided.append(input.query)
        return SimpleNamespace(credited=True, disclosure="credited")

    def schedule(input: MemorySearchInput, hits: list[Any]) -> None:
        credited.append([h.memory_key for h in hits])

    monkeypatch.setattr(computed, "_maybe_derived_aggregate", count)
    monkeypatch.setattr(telemetry, "_recall_credit_decision", decide)
    monkeypatch.setattr(telemetry, "_schedule_recall_credit", schedule)
    _hold(world, **dict.fromkeys(held, ()))
    out = await handler.handle_memory_search_op(_asked(auto_touch=True))
    assert _keys(out) == ["derived_aggregate", *held]
    # Each pass starts one decision, served or not: with no stored row the pool is empty,
    # and the read-your-writes retry is a second pass. Only a stored row served takes the
    # credit.
    assert len(decided) == (1 if held else 2)
    assert out.reinforcement == ("credited" if held else None)
    assert credited == ([held] if held else [])


async def test_a_replaced_row_does_not_rise_in_place_of_the_row_that_holds_its_text(
    world: SimpleNamespace,
) -> None:
    """The window ends with an undecided row, and past it stand two sessions' rows of one key
    with one text, the replaced one first: the row that holds rises."""
    _hold(world, a=(), b=(), x=(UNDECIDED,), engine=())
    held = world.hits_by_ns["ns"]
    new = replace(held.pop(), status="active")
    old = replace(new, status="superseded", identity=("a", "-", "s-old"), rank_score=0.875)
    held += [old, new]
    out = await handler.handle_memory_search_op(_asked(include_superseded=True))
    assert _keys(out) == ["a", "b", "engine"]
    assert out.results[2].status == "active"


async def test_an_answer_with_no_such_row_is_the_one_without_the_step(
    world: SimpleNamespace,
) -> None:
    _hold(world, a=(), b=(HERE,), c=(), d=())

    async def answer(asked: MemorySearchInput) -> str:  # but for its timings
        timings = {"retrieval_work", "fallback_elapsed_ms"}
        return (await handle_memory_search(asked)).model_dump_json(exclude=timings)

    ranks = _asked()
    ranks._ranks_settled = rank_reasons([])
    assert await answer(ranks) == await answer(_asked())


@pytest.mark.parametrize("line", [None, ServeLine(repo=HERE.removeprefix("repo:"))])
async def test_a_search_another_op_makes_keeps_its_order(
    world: SimpleNamespace, line: ServeLine | None
) -> None:
    """memory.ask and memory.apply search in process, and so does a pack, which names its
    line: none of them says which rows rank lower."""
    _hold(world, x=(SESSION,), y=(ELSEWHERE,), a=())
    asked = _asked()
    asked._serve_line = line
    assert _keys(await handle_memory_search(asked)) == ["x", "y", "a"]


@pytest.mark.usefixtures("pages")
async def test_a_parked_page_reads_its_upstream_notes_beside_its_guidance(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.search import guidance, output

    _hold(world, a=(HERE,), b=(HERE,), c=(HERE,), d=(HERE,))
    first = await handler.handle_memory_search_op(_asked(top_k=2, paging=True))
    assert _keys(first) == ["a", "b"] and first.next_page
    # Only the guidance reads the protection marks.
    guiding = asyncio.Event()
    moves: list[bool] = []
    protected = guidance.mark_protected

    async def protecting(org: str, pairs: Any, *, timeout_s: float) -> Any:
        guiding.set()
        return await protected(org, pairs, timeout_s=timeout_s)

    async def flag(input: Any, hits: list[Any], *, move: bool) -> None:
        await guiding.wait()
        # Ends after the guidance's reads: only a guidance that awaits it sees the flags.
        await asyncio.sleep(0.01)
        for hit in hits:
            hit._upstream_flag = "changed"
        moves.append(move)

    patch_handler_name(monkeypatch, "mark_protected", protecting)
    monkeypatch.setattr(output, "flag_upstream", flag)
    second = handler.handle_memory_search_op(_asked(top_k=2, paging=True, page=first.next_page))
    page = await asyncio.wait_for(second, 5)
    assert _keys(page) == ["c", "d"] and moves == [False]
    # The page's guidance waits for the read before it reads the flags.
    assert all(
        hit.use_guidance is not None and hit.use_guidance.freshness.upstream == "changed"
        for hit in page.results
    )


@pytest.mark.usefixtures("pages")
async def test_a_parked_page_reads_the_upstream_notes_of_the_rows_it_can_serve(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.search import output

    _hold(world, a=(HERE,), b=(HERE,), c=(HERE,), d=(HERE,))
    first = await handler.handle_memory_search_op(_asked(top_k=2, paging=True))
    flagged: list[str] = []

    async def stale_flags(org: str, namespace: str, hits: list[Any]) -> list[bool]:
        return [h.memory_key == "d" for h in hits]

    async def flag(input: Any, hits: list[Any], *, move: bool) -> None:
        flagged.extend(h.memory_key for h in hits)

    monkeypatch.setattr(output.pg_validation, "stale_flags", stale_flags)
    monkeypatch.setattr(output, "flag_upstream", flag)
    second = await handler.handle_memory_search_op(
        _asked(top_k=2, paging=True, page=first.next_page)
    )
    assert _keys(second) == ["c"]
    assert flagged == ["c"]
