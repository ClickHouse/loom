"""memory.search ranks what is settled and holds where the caller works above what does
not, through the real handler: the vector leg and the head read are faked."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory import store
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.app import search_pages
from server.memory.app.loom_search import fanout
from server.memory.app.search import computed, handle_memory_search, handler, telemetry
from server.memory.domain.fact_scope import PROPOSED_TAG, ServeLine, rank_reasons
from server.memory.domain.request_repo import (
    set_request_lineage,
    set_request_repo,
    set_request_repos,
)
from server.memory.domain.search_types import SearchHit
from server.observability import invocation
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
        held = {h.memory_key: h for h in env.hits_by_ns["ns"]}
        return {
            k: {
                "version": 1,
                "status": "active",
                "tags": held[k[-1]].tags,
                "content_sha256": k[-1],
                "memory_type": held[k[-1]].memory_type,
            }
            | env.heads.get(k[-1], {})
            for k in keys
        }

    patch_handler_name(monkeypatch, "guidance_heads", heads)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.3)
    monkeypatch.setattr(settings, "memory_search_code_changed_places", 3)
    set_request_repo(HERE)
    set_request_repos("")
    set_request_lineage("")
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

    async def touch(ctx: Any) -> None:
        credited.append(sorted(h.memory_key for h in ctx.final_hits))

    monkeypatch.setattr(handler, "_schedule_auto_touch", touch)
    _hold(world, x=(ELSEWHERE,), y=(ELSEWHERE,), a=())
    assert await _order(top_k=1) == ["a"]
    assert credited == [["a"]]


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
    assert out.reinforcement == ("credited" if held else None)
    assert (len(decided), credited) == ((1, [held]) if held else (0, []))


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
