"""`include_superseded` on `search.query` (`loom_search`): every memory search it runs is
sent the field, a fact a later write replaced says so in the text and in the lean result,
such a fact neither stands in for a current one nor takes a hit out of the answer, and no
similarity floor takes it off a page that holds the fact that replaced it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_loom_search import SearchInput
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchOutput,
    _MemorySearchHit,
)
from server.memory.app.ask.reader_render import reader_block
from server.memory.app.loom_search import fanout, repo_decisions
from server.memory.app.loom_search import plan as loom_plan
from server.memory.app.loom_search.answer_first import (
    HELD_BACK,
    answer_first,
    apply_precision_floor,
    cap_chunks_behind_fact,
)
from server.memory.app.search import computed, pg_validation
from server.memory.app.search.evidence import _apply_min_similarity_floor
from server.memory.app.search.scoring import one_per_key
from server.memory.app.search_pages import split_tail
from server.memory.domain.context_block import (
    assemble_context_block,
    cap_chunk_share,
    cap_rows_per_key,
    next_rows,
)
from server.memory.domain.fact_quality import drop_junk_and_restatements
from server.settings import settings
from server.transport import mcp_tools
from server.transport.lean_results import lean_search_result

HOME, TEAM = "home", "team"
LABEL = "[superseded 2026-09-10; replaced by engine/new]"


def _hit(key: str, text: str, similarity: float = 0.6, **fields: Any) -> dict[str, Any]:
    return {
        "memory_key": key,
        "memory_type": "semantic",
        "content_excerpt": text,
        "namespace": HOME,
        "source": "fact",
        "status": "active",
        "similarity": similarity,
        "rank_score": similarity,
        **fields,
    }


def _replaced(similarity: float = 0.6, **fields: Any) -> dict[str, Any]:
    return _hit(
        "engine/old",
        "The storage engine is SQLite",
        similarity,
        status="superseded",
        **{
            "superseded_by": "engine/new",
            "superseded_at": "2026-09-10 12:00:00",
            **fields,
        },
    )


def _current(similarity: float = 0.6, **fields: Any) -> dict[str, Any]:
    return _hit("engine/new", "The storage engine is chDB", similarity, **fields)


@pytest.mark.parametrize("asked", [False, True])
@pytest.mark.parametrize("at", [None, datetime(2026, 9, 1, tzinfo=UTC)])
async def test_every_memory_search_is_sent_the_field(
    monkeypatch: pytest.MonkeyPatch, asked: bool, at: datetime | None
) -> None:
    """Fails when the search now, the one at another time or the scoped repository's
    decision search drops the field, or serves replaced facts to a call that sent none; or
    when either search of now does not follow the link from a fact to the one it replaced."""
    sent: list[MemorySearchInput] = []

    async def search(inp: MemorySearchInput, *_: Any, **__: Any) -> MemorySearchOutput:
        sent.append(inp)
        return MemorySearchOutput(results=[], embedding_model="fake", abstain=True)

    async def no_consent(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    monkeypatch.setattr("server.memory.app.search.past_time.search_at", search)
    monkeypatch.setattr(fanout, "label_memory_hits", no_consent)
    fields = {"include_superseded": True} if asked else {}
    request = SearchInput(org="acme", namespace=HOME, query="storage engine", as_of=at, **fields)
    plan: Any = SimpleNamespace(
        input=request,
        org="acme",
        namespace=HOME,
        query=request.query,
        top_k=5,
        namespace_scope="this",
        parked=None,
        exclude=loom_plan.seen_refs([]),
        named=None,
        namespaces=(HOME,),
        knowledge_at=None,
    )
    if at is None:
        home = fanout._memory_input(plan)
        await repo_decisions.search_repo_decisions(home, "code-kj")
        sent.append(home)
        assert len(sent) == 2
        assert all(inp._follow_replaced for inp in sent)
    else:
        await fanout._memory_at(plan, SimpleNamespace())  # type: ignore[arg-type]
        assert len(sent) == 1
    assert {inp.include_superseded for inp in sent} == {asked}


def test_the_block_and_the_plain_lines_say_a_fact_was_replaced() -> None:
    """Fails when either rendering prints a replaced value as one that holds."""
    hits = [_current(), _replaced()]
    block, _ = reader_block(hits, "which storage engine?", namespace=HOME)
    plain = "\n".join(mcp_tools._memory_section_lines({}, hits, top_k=5, namespace=HOME))
    for text in (block, plain):
        assert f"{LABEL} The storage engine is SQLite" in text
        assert text.count("superseded") == 1


@pytest.mark.parametrize("successor_read", [True, False])
def test_the_lean_result_says_a_fact_was_replaced(successor_read: bool) -> None:
    """Fails when a replaced fact reaches a client that reads the structured half alone
    with nothing that tells it from a current one, the successor's read failed or not."""
    named = {} if successor_read else {"superseded_by": None, "superseded_at": None}
    payload = {
        "memory": {"results": [_current(), _replaced(**named)]},
        "knowledge": {"results": []},
        "profile": {"results": []},
        "conversations": {"results": []},
    }
    current, old = lean_search_result(payload, {}, HOME)["memory"]["results"]
    assert not {"status", "superseded_by", "superseded_at"} & set(current)
    assert old["status"] == "superseded"
    assert old.get("superseded_by") == ("engine/new" if successor_read else None)


def test_a_replaced_fact_does_not_lead_the_answer() -> None:
    """Fails when the value that held before withholds another namespace's current one,
    or a transcript chunk, as the answer to the question."""
    chunks = [_hit(f"chunk:s:{i}", "said", 0.5, source="chunk") for i in range(2)]
    rows = [_replaced(0.62), _current(0.5, namespace=TEAM), *chunks]
    payload: dict[str, Any] = {"memory": {"results": list(rows)}}
    assert cap_chunks_behind_fact(payload, HOME) == 0
    assert answer_first(payload, HOME).row is None
    assert payload["memory"]["results"] == rows
    # A current home fact within the margin leads, and the replaced one stays beside it.
    payload = {"memory": {"results": [_replaced(0.62), _current(0.6)]}}
    lead = answer_first(payload, HOME).row
    assert lead is not None and lead["memory_key"] == "engine/new"
    assert [h["memory_key"] for h in payload["memory"]["results"]] == ["engine/new", "engine/old"]


def test_a_replaced_fact_restates_nothing_and_is_no_restatement() -> None:
    """Fails when "with pytest" and the "with pytest and four workers" that replaced it
    count as one statement, so one of the two is not served, or when the replaced value
    drops the passage that says why it changed."""
    old = SimpleNamespace(**_hit("cmd", "Run tests with pytest", status="superseded"))
    new = SimpleNamespace(**_hit("cmd", "Run tests with pytest and four workers"))
    why = SimpleNamespace(
        **_hit("chunk:s:1", "Run tests with pytest got slow, so four", source="chunk")
    )
    for pool in ([old, new, why], [new, old, why]):
        kept, dropped = drop_junk_and_restatements(pool)
        assert {id(h) for h in kept} == {id(h) for h in pool}, dropped


@pytest.mark.parametrize(("old_sim", "new_sim"), [(0.7, 0.6), (0.6, 0.7)])
async def test_a_replaced_decision_and_the_current_one_of_its_key_are_both_served(
    monkeypatch: pytest.MonkeyPatch, old_sim: float, new_sim: float
) -> None:
    """Fails when the merge of the scoped repository's decisions keeps one row of a key
    written again from another session: the replaced one in place of the current one, or
    the current one without the replaced one the caller asked for."""

    def decision(text: str, similarity: float, status: str) -> _MemorySearchHit:
        return _MemorySearchHit(
            memory_key="decision:engine",
            memory_type="decision",
            content_excerpt=text,
            distance=1 - similarity,
            similarity=similarity,
            rank_score=similarity,
            status=status,
        )

    async def search(inp: MemorySearchInput) -> MemorySearchOutput:
        rows = [decision("SQLite", old_sim, "superseded"), decision("chDB", new_sim, "active")]
        rows.sort(key=lambda h: -h.similarity)
        out = MemorySearchOutput(results=rows if inp.namespace == TEAM else [], embedding_model="f")
        out._settled_input = inp
        return out

    async def no_credit(*_: Any) -> None:
        return None

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    monkeypatch.setattr("server.memory.app.search.telemetry.credit_merged_hits", no_credit)
    asked = MemorySearchInput(org="acme", namespace=HOME, query="engine", include_superseded=True)
    out = await repo_decisions.memory_with_repo_decisions(asked, repo_namespace=TEAM)
    assert {(h.status, h.content_excerpt) for h in out.results} == {
        ("superseded", "SQLite"),
        ("active", "chDB"),
    }


def test_a_replaced_row_takes_no_place_from_the_row_of_its_key() -> None:
    """Fails when a decision replaced under its own key is served in place of the one
    that holds, which one item per key would then leave out."""
    old, new = (SimpleNamespace(memory_key="d", status=s) for s in ("superseded", "active"))
    assert one_per_key([old, new, old], HOME) == [old, new]


def _row(text: str, rank: float, status: str = "active", **fields: Any) -> SimpleNamespace:
    """A stored row of the key `engine`, its session named by its place in the ranking."""
    row = SimpleNamespace(**_hit("engine", f"{text} (#engine)", rank, status=status, **fields))
    row._row_identity = ("a", "-", f"s{rank}")
    return row


def test_a_value_its_key_still_holds_is_served_from_the_row_that_holds_it() -> None:
    """Fails when a value written again from another session is shown as history: the
    replaced row of the same text ranks first and takes the current row's place. The
    replaced row is left for a later page, a chunk of the text does not count as the row that
    holds, and another namespace's row neither."""
    old, new, other = _row("chDB", 0.9, "superseded"), _row("chDB", 0.8), _row("SQLite", 0.7)
    pool = [old, new, other]
    assert assemble_context_block(pool, top_k=1) == [new]
    block = assemble_context_block(pool, top_k=5)
    assert block == [new, other]
    assert split_tail(pool, block)[1] == [old]
    chunk = _row("chDB", 0.8, "", source="chunk", parent_memory_key="engine")
    assert old in assemble_context_block([old, chunk], top_k=5)
    elsewhere = _row("chDB", 0.8, namespace=TEAM)
    assert assemble_context_block([old, elsewhere], top_k=5) == [old, elsewhere]


def test_a_chunks_place_goes_to_the_row_that_holds_not_to_the_one_it_replaced() -> None:
    """Fails when the refill of the places surplus chunks give up reads the replaced row the
    page left out, which ranks above the row that holds its text."""
    said = [_hit(f"chunk:s:{n}", f"said {n}", 0.9 - n / 100, source="chunk") for n in (1, 2)]
    chunks = [SimpleNamespace(**c) for c in said]
    old, new = _row("chDB", 0.6, "superseded"), _row("chDB", 0.5)
    pool = [*chunks, old, new]
    assert cap_chunk_share(chunks, pool, top_k=2, max_share=0.5) == ([chunks[0], new], 1)


@pytest.mark.parametrize("source", ["fact", "anchor"])
@pytest.mark.parametrize(
    ("before", "now"),
    [
        ("旧引擎", "新引擎"),
        ("the storage engine is sqlite these days", "the storage engine is chdb these days"),
    ],
    ids=["no-ascii", "one-word-apart"],
)
def test_a_replaced_row_does_not_make_the_current_one_a_repeat(
    source: str, before: str, now: str
) -> None:
    """Fails when the row that holds is dropped as a repeat of the better-ranked row it
    replaced: values with no ASCII letter compare equal, and a row the key match added is
    dropped when most of its words were served."""
    old, new = _row(before, 0.9, "superseded"), _row(now, 0.8, source=source)
    assert assemble_context_block([old, new], top_k=5) == [old, new]


def test_replaced_rows_are_capped_apart_from_the_rows_of_their_key_that_hold() -> None:
    """Fails when better-ranked replaced rows of a key, or a later-dated one, take the places
    the cap leaves its current row, or keep it from rising into the page."""
    old = [
        _row(f"engine {n}", 0.9 - n / 100, "superseded", valid_at=f"2026-09-0{n}") for n in (1, 2)
    ]
    new = _row("chDB", 0.5, valid_at="2026-08-01")
    assert cap_rows_per_key([*old, new], 1) == [old[0], new]
    assert cap_rows_per_key([*old, new], 2) == [*old, new]
    assert next_rows([new], [old[0]], 2, HOME) == [new]


async def test_a_stale_rows_place_goes_to_the_row_that_holds_not_to_the_one_it_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the page Postgres checked is refilled with the replaced row the page left
    out: before the row that holds its text, or beside it. It stays for a later page. Fails
    too when a stale row, on the page or in the remainder, still counts as the one that
    holds the text and keeps the replaced row off the page."""
    old, new = _row("chDB", 0.6, "superseded"), _row("chDB", 0.5)
    gone, other = _row("gone", 0.9, version=1), _row("SQLite", 0.4)
    held = _row("chDB", 0.8, version=1)

    async def stale(_org: str, _namespace: str, hits: list[Any]) -> list[bool]:
        return [h is gone or h is held for h in hits]

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_validation, "stale_flags", stale)
    monkeypatch.setattr(pg_validation, "record_page", lambda _ctx: None)
    for page, tail, served, later in (
        ([gone], [old, new, other], [new], [old, other]),
        ([new, gone], [old, other], [new, other], [old]),
        ([gone], [old, other], [old], [other]),
        ([held], [old, other], [old], [other]),
        ([gone], [old, held, other], [old], [other]),
    ):
        ctx: Any = SimpleNamespace(
            input=SimpleNamespace(org="o", namespace=HOME),
            final_hits=page,
            stale_versions={},
            page_tail=tail,
            candidates_total=4,
            candidate_notes=set(),
            stale_dropped=0,
        )
        assert await pg_validation.validate(ctx) == served
        assert ctx.page_tail == later


def _wire_hits(rows: list[dict[str, Any]]) -> list[_MemorySearchHit]:
    """`rows` as the memory search hands them on: each names its writer and its distance."""
    hits = [_MemorySearchHit(**{**h, "distance": 1 - h["similarity"]}) for h in rows]
    for hit in hits:
        hit._row_identity = ("a", hit.user_id or "-", "-")
    return hits


# Each step takes a page and gives the keys it keeps and how many rows it dropped. A row at
# 0.5 is too weak for each of them beside one at 0.77.
_Step = Callable[[list[dict[str, Any]]], tuple[set[str], int]]


def _search_step(rows: list[dict[str, Any]]) -> tuple[set[str], int]:
    kept = _apply_min_similarity_floor(_wire_hits(rows), 0.6, top_k=5, mode="drop")
    return {h.memory_key for h in kept}, len(rows) - len(kept)


def _flagged_step(rows: list[dict[str, Any]]) -> tuple[set[str], int]:
    flagged = [{**h, "below_threshold": h["similarity"] < 0.65 or None} for h in rows]
    out = fanout.drop_flagged_hits({"results": [h.model_dump() for h in _wire_hits(flagged)]})
    return {h["memory_key"] for h in out["results"]}, out.get("below_threshold_dropped", 0)


def _precision_step(rows: list[dict[str, Any]]) -> tuple[set[str], int]:
    payload: dict[str, Any] = {"memory": {"results": rows}}
    dropped = apply_precision_floor(payload, HOME, floor=0.6)
    return {h["memory_key"] for h in payload["memory"]["results"]}, dropped


def _lead_step(rows: list[dict[str, Any]]) -> tuple[set[str], int]:
    payload: dict[str, Any] = {"memory": {"results": rows}}
    answer_first(payload, HOME)
    held = payload.get(HELD_BACK, {}).get("memory", {})
    return {h["memory_key"] for h in payload["memory"]["results"]}, sum(held.values())


@pytest.fixture(params=[_search_step, _flagged_step, _precision_step, _lead_step])
def step(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> _Step:
    """Each step from the memory search's own floor to the reply that drops by similarity."""
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.3)
    return request.param  # type: ignore[no-any-return]


LEAD = _hit("lead", "chDB runs in the process", 0.77)


@pytest.mark.parametrize(
    "replaced",
    [
        [_replaced(0.5)],
        # The one before it ranks first, and only the row it names keeps it.
        [_replaced(0.5, memory_key="engine/first", superseded_by="engine/old"), _replaced(0.5)],
        [_replaced(0.5, user_id="-")],
    ],
    ids=["one", "chain", "a-team-row-one-user-replaced"],
)
def test_a_replaced_fact_stays_with_the_fact_that_replaced_it(
    step: _Step, replaced: list[dict[str, Any]]
) -> None:
    """Fails when "what did we use before switching to chDB?" loses the value it asks for:
    the question names only the new value, so the old one is under a floor. A weak row that
    was not replaced is still dropped, and alone counted."""
    page = [_current(0.77, user_id="alice"), *replaced, _hit("weak", "Lunch is at noon", 0.5)]
    assert step(page) == ({"engine/new", *(h["memory_key"] for h in replaced)}, 1)


@pytest.mark.parametrize(
    ("rest", "dropped"),
    [
        ([_replaced(0.5)], {"engine/old"}),
        ([_current(0.77), _replaced(0.5, superseded_by=None)], {"engine/old"}),
        ([_current(0.5), _replaced(0.5)], {"engine/new", "engine/old"}),
        ([_current(0.77, namespace=TEAM), _replaced(0.5)], {"engine/old"}),
        ([_current(0.77, user_id="bob"), _replaced(0.5, user_id="alice")], {"engine/old"}),
        ([_current(0.5)], {"engine/new"}),
    ],
    ids=["absent", "unnamed", "dropped-too", "other-namespace", "other-user", "none-replaced"],
)
def test_a_replaced_fact_leaves_without_the_fact_that_replaced_it(
    step: _Step, rest: list[dict[str, Any]], dropped: set[str]
) -> None:
    """Fails when a floor lets in a replaced fact nothing on the page speaks for. A page with
    no replaced fact, as every search that did not ask for them has, is judged by similarity
    alone."""
    page = [LEAD, *rest]
    assert step(page) == ({h["memory_key"] for h in page} - dropped, len(dropped))


def test_a_replaced_fact_kept_over_its_flag_is_served_without_it() -> None:
    """Fails when the row the question asks for is marked as a weak hit to ignore, or is
    copied, which leaves `search_sections` no search model for it."""
    old, new = _replaced(0.5, below_threshold=True), _current(0.77)
    served = fanout.drop_flagged_hits({"results": [old, new]})["results"]
    assert [id(h) for h in served] == [id(new), id(old)]
    assert "below_threshold" not in old


def test_a_tracker_verdict_cuts_a_weak_replaced_fact_before_a_current_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a replaced fact under the floor, ranked second, takes one of the places a
    verdict leaves and a current fact that cleared the floor is held back."""
    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.3)
    new, *others = [_current(0.77), _hit("a", "Lunch is at noon", 0.6), _hit("b", "Tea", 0.55)]
    payload: dict[str, Any] = {
        "tracker": {"verdict": "likely_duplicate"},
        "memory": {"results": [new, _replaced(0.2), *others]},
    }
    answer_first(payload, HOME)
    assert payload["memory"]["results"] == [new, *others]
    assert payload[HELD_BACK] == {"memory": {"tracker_verdict_leads": 1}}


def test_a_governed_definition_keeps_the_fact_it_replaced() -> None:
    """Fails when the definition that leads the section, which no floor reads, does not count
    as the successor on the page."""
    governed = _current(0.0, governed=True, memory_type="definition")
    rows = [governed, LEAD, _replaced(0.1)]
    payload: dict[str, Any] = {"memory": {"results": list(rows)}}
    assert answer_first(payload, HOME).row is LEAD
    assert payload == {"memory": {"results": rows}}


@pytest.mark.parametrize(("sent", "kept"), [(None, True), (0.6, False)])
async def test_the_searchs_own_floor_keeps_a_replaced_fact_last_and_a_floor_sent_is_a_bound(
    monkeypatch: pytest.MonkeyPatch, sent: float | None, kept: bool
) -> None:
    """Fails when a replaced fact under the calibrated floor is dropped, or keeps a rank above
    the rows that cleared it, whose first the confidence is read from, or is served under a
    `min_similarity` the request sent."""

    async def none(*_: Any) -> int:
        return 0

    for leg in ("_maybe_temporal_diff", "_maybe_derived_aggregate", "_evidence_support_count"):
        monkeypatch.setattr(computed, leg, none)
    asked = MemorySearchInput(
        org="o",
        namespace=HOME,
        query="engine",
        floor_mode="drop",
        include_superseded=True,
        min_similarity=sent,
    )
    ctx: Any = SimpleNamespace(
        input=asked, clock=SimpleNamespace(mark=lambda *_: None), actual_work={}, page_tail=[]
    )
    run: Any = SimpleNamespace(ns_calibration=SimpleNamespace(noise_floor=0.6))
    page = _wire_hits([_replaced(0.5), _current(0.77)])
    hits, _, _ = await computed._floor_and_computed_evidence(ctx, run, page)
    assert hits == ([page[1], page[0]] if kept else [page[1]])
    assert page[0].score_components == ({"below_floor": 1.0} if kept else {})
