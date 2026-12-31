"""The caller's private notes beside a memory search, through the real handler: the vector
leg and the head read are faked. The namespace's results are those of the same search
without the notes, whatever the read of the notes does."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from server.auth.authz import Role
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import cut_deadline
from server.identity.app import namespace_visibility
from server.llm import embedding_route
from server.llm.embedding_route import UNNAMED, Reads
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import names_replaced, private_notes, search_pages
from server.memory.app.search import guidance, handle_memory_search, handler, taken_up
from server.memory.app.serve_line import mark_hits
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.record_kinds import private_where
from server.memory.domain.search_types import SearchHit
from server.observability import degradations
from server.settings import settings
from tests.unit._memory_search_pkg import patch_handler_name
from tests.unit._search_pages_fakes import PageStore, search_hit
from tests.unit.memory_search_fakes import install_search_fakes

TEAM, HOME, TAG = "ns", "personal-ada", "private-to:ns"


def _hit(key: str, sim: float, *, agent: str | None = None) -> SearchHit:
    return SearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"fact about {key}",
        distance=1.0 - sim,
        rank_score=sim,
        version=1,
        identity=(agent, "-", "-") if agent else None,
        content_sha256=key,
        tags=[TAG] if agent else [],
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A team with one row, and a home whose leg answers four notes about it."""
    env = install_search_fakes(monkeypatch)
    env.hits_by_ns[TEAM] = [_hit("rule", 0.9)]
    env.hits_by_ns[HOME] = [_hit(f"note-{i}", 0.8 - i / 100, agent="helper") for i in range(4)]

    async def held(org: str, team: str) -> private_notes.PrivateReach:
        env.asked = team
        return private_notes.PrivateReach(HOME, team, "ada@example.com", org)

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        row = {"version": 1, "status": "active", "actor": "human:ada", "tags": [TAG]}
        return {k: {**row, "content_sha256": k[-1]} for k in keys}

    env.asked = ""
    monkeypatch.setattr(private_notes, "held", held)
    monkeypatch.setattr(taken_up, "guidance_heads", heads)
    return env


async def _search(
    *, private: bool = True, marked: bool = False, line: ServeLine | None = None, **more: Any
) -> Any:
    asked = MemorySearchInput(
        **{"namespace": TEAM, **more},
        org="o",
        agent="a",
        query="what is the rule",
        auto_touch=False,
    )
    asked._private_notes, asked._names_replaced, asked._serve_line = private, marked, line
    degradations.begin()
    return await handle_memory_search(asked)


def _team(out: Any) -> list[tuple[str, float]]:
    return [(h.memory_key, h.rank_score) for h in out.results]


@pytest.fixture
def stalled(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The home's leg never answers."""
    import server.memory.app.retrieval as retrieval

    faked = retrieval.vector_search

    async def leg(q: Any, **_: Any) -> list[SearchHit]:
        if q.namespace == HOME:
            await asyncio.Event().wait()
        return list(await faked(q))

    monkeypatch.setattr(retrieval, "vector_search", leg)


@pytest.mark.parametrize("cut", [False, True])
async def test_a_slow_home_is_cut_and_noted(
    stalled: None, monkeypatch: pytest.MonkeyPatch, cut: bool
) -> None:
    """After the read's own bound, or sooner when the caller cuts the search before it: a
    section of `search.query` that is still running then answers nothing."""
    alone = await _search(private=False)
    monkeypatch.setattr(taken_up, "BUDGET_S", 60 if cut else 0.05)
    ends = asyncio.get_running_loop().time() + (0.1 if cut else 60)
    with cut_deadline.cut_at(ends):
        out = await asyncio.wait_for(_search(), 10)
    assert _team(out) == _team(alone) == [("rule", 0.9)]
    assert out.private_results == [] and out._private_verdict == (True, 0.0)
    assert degradations.current() == ["memory.search: private_notes_unread (TimeoutError)"]


async def test_a_slow_mark_costs_a_cut_search_no_hit(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the marks of a replaced decision are waited for past the caller's cut: it
    then serves neither the team's hits nor the notes."""

    async def listed(_org: str, _namespace: str) -> None:
        await asyncio.Event().wait()

    async def allowed(*_: Any) -> bool:
        return True

    monkeypatch.setattr(names_replaced, "listed", listed)
    monkeypatch.setattr(private_notes, "allowed", allowed)
    async with asyncio.timeout(1) as cut:
        with cut_deadline.cut_at(cut.when() or 0):
            out = await _search(marked=True)
    assert _team(out) == [("rule", 0.9)] and len(out.private_results) == 3
    assert degradations.current() == ["memory.search: names_replaced_unread (TimeoutError)"]


async def test_the_vector_report_describes_the_teams_read_alone(world: Any) -> None:
    """Fails when the legs of the notes' read are noted beside the team's own."""
    out = await _search()
    assert len(out.private_results) == 3
    reported = {q.namespace: q.reports_vector_leg for q in world.search_queries}
    assert reported == {TEAM: True, HOME: False}


async def test_three_notes_of_any_agent_by_their_tag_alone(world: Any) -> None:
    out = await _search()
    assert _team(out) == [("rule", 0.9)] and "private_results" in out.model_dump()
    assert [(h.namespace, h.memory_key, h.author) for h in out.private_results] == [
        (HOME, f"note-{i}", "human:ada") for i in range(3)
    ]
    abstained, confidence = out._private_verdict
    assert not abstained and confidence > 0
    (read,) = [q for q in world.search_queries if q.namespace == HOME]
    assert (read.private_tag, read.agent) == (TAG, "*")
    assert degradations.current() == []


@pytest.mark.parametrize("chars", [400, 1000])
async def test_private_snippets_keep_the_match_inside_the_excerpt_limit(
    world: Any, monkeypatch: pytest.MonkeyPatch, chars: int
) -> None:
    monkeypatch.setattr(settings, "memory_search_excerpt_chars", 200)
    text = "Routine configuration. " * 34 + "Use the rule in src/net.py."
    for ns in (TEAM, HOME):
        world.hits_by_ns[ns][0] = replace(world.hits_by_ns[ns][0], content_excerpt=text)

    out = await _search(bodies="excerpt", snippet_chars=chars)
    excerpt = out.private_results[0].content_excerpt
    assert excerpt == out.results[0].content_excerpt
    assert "Use the rule in src/net.py." in excerpt
    assert len(excerpt) <= 200


async def test_a_taken_up_namespace_is_read_without_its_private_notes(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They are its owner's: a colleague who took the namespace up is answered none."""

    async def taken(org: str, namespace: str) -> list[str]:
        return ["personal-lee"]

    path = "server.identity.app.namespace_membership.taken_up_memory_namespaces"
    monkeypatch.setattr(path, taken)
    await _search(namespace_scope="taken_up")
    tags = {q.namespace: q.private_tag for q in world.search_queries}
    assert tags == {TEAM: None, "personal-lee": "", HOME: TAG}


def test_a_statement_asks_for_every_row_for_no_note_or_for_one_teams() -> None:
    for asked, where, bound in (
        (None, [], {}),
        ("", ["NOT arrayExists(t -> startsWith(t, 'private-to:'), tags)"], {}),
        (TAG, ["has(tags, {private_tag:String})"], {"private_tag": TAG}),
    ):
        params: dict[str, Any] = {}
        assert (private_where(asked, params), params) == (where, bound)


@pytest.mark.parametrize(
    "asked", [{"private": False}, {"scope": "shared"}, {"read_scope": "own_user", "user_id": "ada"}]
)
async def test_a_search_that_serves_none_asks_for_none(world: Any, asked: dict[str, Any]) -> None:
    """A search another op runs in process, and one below the whole namespace."""
    out = await _search(**asked)
    assert world.asked == "" and "private_results" not in out.model_dump()


@pytest.fixture
def all_mine(world: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What an `all_mine` search from the team asks with, over it, its caller's home and,
    after no close hit in those two, a public namespace that holds nothing."""

    async def mine(org: str, subject: str | None = None) -> list[str]:
        return [TEAM, HOME, "wiki"]

    async def visibility(org: str, namespaces: list[str]) -> dict[str, str]:
        return {TEAM: "private", HOME: "private", "wiki": "public"}

    monkeypatch.setattr("server.auth.context.resolve_my_namespaces", mine)
    monkeypatch.setattr(namespace_visibility, "visibility_map", visibility)
    monkeypatch.setattr(guidance, "guidance_heads", taken_up.guidance_heads)
    monkeypatch.setattr(guidance, "judged_heads", taken_up.guidance_heads)
    return {"private": False, "namespace_scope": "all_mine"}


@pytest.mark.parametrize(("ranked", "abstains"), [(False, False), (True, False), (True, True)])
async def test_a_note_that_answers_alone_is_an_empty_answer_to_the_team(
    world: Any,
    all_mine: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    ranked: bool,
    abstains: bool,
) -> None:
    """Beside no result of the team, or ranked among those of an `all_mine` search, which it
    ends before the public namespace: the caller reads no word of where it looked, or over
    MCP, when the search abstains, the namespaces it read. The team's part says what the same
    search says to a person who wrote none."""

    async def looks(org: str, team: str) -> bool:
        return True

    monkeypatch.setattr(private_notes, "searched", looks)
    if abstains:
        monkeypatch.setattr(handler, "call_transport", lambda: "mcp")
        monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.95)
    asked = {**all_mine, "private": True} if ranked else {}
    world.hits_by_ns[TEAM] = []
    noted = await _search(**asked)
    world.hits_by_ns[HOME] = []
    empty = await _search(**asked)
    assert bool(noted.results) == ranked and bool(noted.private_results) != ranked
    assert not (empty.results or empty.private_results)

    where = await handler._where(noted._settled_input, noted)
    nothing = await handler._where(empty._settled_input, empty)
    assert where.team == nothing.team == nothing.own and ("wiki" in nothing.own) == ranked
    assert where.own == (nothing.own.replace(", wiki", "") if abstains else "")
    part = handler._without_notes(noted, TEAM, where.team)
    assert part is not None and (part.results, part.private_results) == ([], [])
    assert part.searched == nothing.team


@pytest.mark.parametrize(
    ("line", "namespace", "reads"),
    [
        pytest.param(None, TEAM, {TEAM: None, HOME: None}, id="a search"),
        pytest.param(ServeLine(), TEAM, {TEAM: None, HOME: "", "wiki": ""}, id="a pack"),
        pytest.param(ServeLine(), HOME, {HOME: None, TEAM: ""}, id="a pack of the home"),
    ],
)
async def test_a_packs_legs_read_no_private_note_of_another_namespace(
    world: Any,
    all_mine: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    line: ServeLine | None,
    namespace: str,
    reads: dict[str, str | None],
) -> None:
    """A note this close to the query ends an `all_mine` search before the public namespace.
    It ends no pack's, whose other rows are those of a person who wrote none; the notes of
    the pack's own namespace are its memories."""
    import server.memory.app.retrieval as retrieval

    faked = retrieval.vector_search

    async def leg(q: Any, **_: Any) -> list[SearchHit]:
        return [h for h in await faked(q) if q.private_tag is None or not h.tags]

    monkeypatch.setattr(retrieval, "vector_search", leg)
    world.hits_by_ns[TEAM] = [_hit("rule", 0.2)]
    out = await _search(**all_mine, line=line, namespace=namespace)
    assert {q.namespace: q.private_tag for q in world.search_queries} == reads
    noted = any(h.memory_key.startswith("note-") for h in out.results)
    assert noted == (reads[HOME] is None)


async def test_the_teams_count_leaves_out_a_note_the_floor_took_off_the_page(
    world: Any, all_mine: dict[str, Any]
) -> None:
    world.hits_by_ns[TEAM] = [_hit(f"rule-{i}", 0.7) for i in range(3)]
    world.hits_by_ns[HOME] = [_hit("note", 0.5, agent="helper")]
    out = await _search(**all_mine, top_k=10, min_similarity=0.6, floor_mode="drop")
    assert len(out.results) == 3 and out.candidates_total == 4
    assert handler._without_notes(out, TEAM, "").candidates_total == 3


@pytest.mark.parametrize(
    ("rules", "first_pass", "total"),
    [
        pytest.param(2, 0.5, 3, id="ranked past the page, then on it"),
        pytest.param(2, None, 2, id="in no count"),
        pytest.param(1, None, 2, id="on a page longer than the pool"),
    ],
)
async def test_a_note_a_retry_found_leaves_the_teams_count_as_it_was(
    world: Any,
    all_mine: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    rules: int,
    first_pass: float | None,
    total: int,
) -> None:
    """The retry's rows join the page, not the pool the count is of: a note is taken off
    the count once where the first pass ranked it too, and not at all where none counts it."""
    world.hits_by_ns[TEAM] = [_hit(f"rule-{i}", 0.6 - i / 100) for i in range(rules)]
    world.hits_by_ns[HOME] = [_hit("note", first_pass, agent="helper")] if first_pass else []

    async def judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        world.hits_by_ns[HOME] = [_hit("note", 0.8, agent="helper")]
        return False, "the rule in other words"

    monkeypatch.setattr("server.memory.app.search_llm.judge_results_iteratively", judge)
    out = await _search(**all_mine, top_k=2, recipe="quality")
    assert "note" in [h.memory_key for h in out.results] and out.candidates_total == total
    assert handler._without_notes(out, TEAM, "").candidates_total == rules


@pytest.mark.parametrize("cut", [False, True])
async def test_the_teams_count_leaves_out_the_notes_a_page_does_not_hold(
    all_mine: dict[str, Any], monkeypatch: pytest.MonkeyPatch, cut: bool
) -> None:
    """An `all_mine` search ranks its caller's notes after the rule: neither its own ledger
    row nor that of a later page, of its ranked tail or of a reply cut from it, counts one."""
    store = PageStore()
    patch_handler_name(monkeypatch, "get_client", lambda: store)
    monkeypatch.setattr(search_pages, "get_client", lambda: store)
    asked = MemorySearchInput(
        org="o",
        namespace=TEAM,
        agent="*",
        query="what is the rule",
        namespace_scope="all_mine",
        top_k=2 if cut else 1,
        paging=not cut,
    )

    def counts(out: Any) -> tuple[list[str], int, list[str], int]:
        team = private_notes.team_part(out)
        keys = [[h.memory_key for h in part.results] for part in (out, team)]
        return keys[0], out.candidates_total, keys[1], team.candidates_total

    out = await handler.handle_memory_search_op(asked)
    first, pool = (["rule", "note-0"], 5) if cut else (["rule"], 4)
    assert counts(out) == (first, pool, ["rule"], 1)
    page = out.next_page
    if cut:
        park = search_pages.memory_search_parker(out, None, asked)
        parked = await park([out.results[1].model_dump()], 1)
        assert parked is not None
        page = parked.arguments["page"]
    later = await handler.handle_memory_search_op(asked.model_copy(update={"page": page}))
    assert counts(later) == (["note-0"], pool, [], 1)


def test_a_note_marked_again_says_private_once() -> None:
    """Both passes of a search that retried label the row the second one found."""
    note = search_hit("note", 0.9, ns=HOME)
    note._scope_tags = (TAG,)
    note.mark_private(note._scope_tags)
    for _ in range(2):
        mark_hits("o", [note], ServeLine())
        assert note.fact_scope_label == "(private)"


@pytest.mark.parametrize(("person", "reads"), [("ada@example.com", (UNNAMED,)), ("", (TEAM,))])
async def test_the_query_names_the_team_to_a_route_unless_a_persons_notes_may_be_read(
    world: Any, monkeypatch: pytest.MonkeyPatch, person: str, reads: tuple[str, ...]
) -> None:
    """A person's notes are found beside the embed, so a search that may read them names no
    single namespace to an org's embedding route; any other caller's names the team."""
    seen: list[Reads | None] = []

    class _Embedder:
        model_name = "fake-embed"

        async def embed(self, text: str) -> list[float]:
            seen.append(embedding_route._searching(True))
            return [0.1] * 8

    monkeypatch.setattr(private_notes, "asking_person", lambda org: person)
    patch_handler_name(monkeypatch, "get_embedder", _Embedder)
    await _search()
    assert seen and set(seen) == {Reads("o", reads)}


@pytest.mark.parametrize(
    ("service_account", "required", "person"),
    [(False, True, "ada@example.com"), (True, True, ""), (False, False, "")],
)
def test_only_a_persons_token_asks_for_private_notes(
    monkeypatch: pytest.MonkeyPatch, service_account: bool, required: bool, person: str
) -> None:
    """Read before the search embeds, so it reads no store."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: required)
    caller = AuthInfo(
        subject="ada@example.com",
        org="o",
        namespaces=(TEAM,),
        roles=(Role.VIEWER,),
        session_id="",
        is_service_account=service_account,
    )
    set_current_auth(caller)
    try:
        assert private_notes.asking_person("o") == person
    finally:
        set_current_auth(None)
