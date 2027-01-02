"""A cached model response of `memory.ask` lists the memory keys its prompt was written
from (`window_keys`), and a user erasure and `memory.redact` delete it by those keys. A
hit that prints the text of memory rows under another key lists their keys beside its
own, as its leg read them: a chunk hit names the memory its passage was cut from
(`parent_memory_key`), and a current-state observation the memory row it repeats, a
session digest the memories it compressed and a derived aggregate the memories whose
derived facts it lists (`derived_from`, which a search serves). The note on code that
moved, a hit of the ask's pool that no response serves, names memories by key in its
lines and lists their keys beside its own the same way (`derived_from`). A superseded
hit is listed also under the row that replaced it (`superseded_by`), which its line
names. An entity summary restates memory rows its stored row keeps no key of, and keeps
its call outside the cache. The ask publishes one list once its window is settled, the
keys of the pool and of every ranked row outside it, and each model call that follows
stores it: a synthesis, whose prompt stands for the ranked rows it leaves out with one
line, the deep pass's selector, whose prompt prints every candidate, the premise check
and the consistency judge. A call that prints memory rows while the ask has published no
key runs outside the cache. A precedent lists each hit under its own key alone, so no
answer is stored as one when a hit of its window quotes or names a memory whose key no
hit of the window has, or keeps its call outside the cache. A precedent lists the ranked
rows its window leaves out beside its hits, as the cache rows do, and the read that
serves it compares none of them. No answer is stored as a precedent when one of those
rows is outside the scopes its key was hashed from. A precedent lists a superseded row of
its window under a hash of the row's content hash, the row that replaced it and the day it
was replaced, and is served again only while each row of its window has the hash it was
stored with."""

from __future__ import annotations

from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.erasure.store import mutations, predicates, steps_graph
from server.llm.cache import current_window_keys, set_window_keys
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import chunk_projection, code_grounding, deep_evidence
from server.memory.app.ask import pool, synthesis
from server.memory.app.context_pack import _hit_evidence
from server.memory.app.retrieval import (
    SearchQuery,
    fetch_current_state_observation,
    fetch_derived_aggregate,
    fetch_entity_summaries,
    fetch_session_summaries,
)
from server.memory.app.retrieval.chunks import _chunk_primary_hit
from server.memory.app.retrieval.side_legs import _record_hits
from server.memory.app.search.assemble import _summary_hit_to_wire
from server.memory.app.search.evidence import _derived_evidence_hit, _temporal_diff_evidence_hit
from server.memory.app.search.vector_legs import _wire_hit
from server.memory.domain.evidence_pack import pack_evidence
from server.memory.domain.precedents import row_sha256
from server.memory.store import decision_purge, redaction
from server.memory.store.rows import identity_key
from server.observability import degradations
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.model_cache_fake import settle
from tests.unit.test_ask_raw_turn_cache import (
    NO_CONFLICT,
    VERDICT,
    _no_source_turns,
    _pinned,
    _replies,
)
from tests.unit.test_ask_raw_turn_cache import cache as cache  # the fixture
from tests.unit.test_current_state_observation import StubCH
from tests.unit.test_derived_facts_plane import _GrabCH
from tests.unit.test_memory_ask import _hit, _search_output
from tests.unit.test_memory_ask_precedents import H1, H2, _ask, _fan_out, _stored_in
from tests.unit.test_memory_ask_precedents import fast_env as fast_env  # the fixture
from tests.unit.test_memory_ask_precedents import prec_env as prec_env  # the fixture
from tests.unit.test_memory_ask_precedents import two_readers as two_readers  # the fixture
from tests.unit.test_memory_code_staleness import _link
from tests.unit.test_memory_verify import _row
from tests.unit.test_profile_redaction import _PROFILE_TABLES, _StatefulLocalCH
from tests.unit.test_rolling_ask_cache import _Cache

needs_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

ANSWER = "Your favorite color is blue [m1]."
_INSERT_ROW = (
    "INSERT INTO loom.llm_response_cache (model, key, org, namespace, text, window_keys) "
    "VALUES ({model:String}, {key:String}, {org:String}, {namespace:String}, {text:String}, "
    "{keys:Array(String)})"
)


async def _observation(key: str, value: str) -> Any:
    """The hit of a current-state observation that repeats the memory `key`, as the
    search's leg reads it and its assembler serves it."""
    row = {
        "namespace": "ns",
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": key,
        "content_excerpt": value,
        "source_class": "asserted",
        "verified": 0,
        "event_date": "2026-01-02",
        "distance": 0.2,
    }
    (hit,) = await fetch_current_state_observation(
        StubCH(returns=[row]),
        org="o",
        namespace="ns",
        agent="*",
        user_id="u",
        session_id=None,
        session_ids=[],
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["city"],
        run_id=None,
    )
    return _summary_hit_to_wire("ns", hit)


# The memories the digest of session `s1` compressed, by key.
_COMPRESSED = {"user_city": "The user lives in Oslo.", "user_job": "The user works as a nurse."}


@pytest.fixture
def digest_sources(monkeypatch: pytest.MonkeyPatch, no_blacklisted_values: None) -> None:
    """The live rows of the memories of `_COMPRESSED`, which the session leg reads to
    check a digest against the memories it compressed."""
    heads = {
        identity_key(row): row
        for row in (
            _row(memory_key=key, value=text, agent="a", user_id="u", session_id="s1")
            for key, text in _COMPRESSED.items()
        )
    }

    async def read(keys: Any, **_kwargs: Any) -> dict[Any, Any]:
        return {key: row for key, row in heads.items() if key in keys}

    monkeypatch.setattr("server.memory.store.summary_sources.memory_rows_by_identity_keys", read)


async def _digest() -> Any:
    """The hit of the digest of session `s1`, which compressed the memories of
    `_COMPRESSED`, as the search's session leg reads it and its assembler serves it."""
    stored = {
        "agent": "a",
        "user_id": "u",
        "session_id": "s1",
        "version": 200,
        "summary_text": "\n".join(_COMPRESSED.values()),
        "distance": 0.2,
        "valid_at_iso": "2026-01-02 00:00:00",
        "derived_from": list(_COMPRESSED),
        "key_facts": list(_COMPRESSED.values()),
    }
    (hit,) = await fetch_session_summaries(
        StubCH(returns=[stored]),
        org="o",
        namespace="ns",
        agent="*",
        user_id="u",
        query_vec=[0.1],
        embedding_model="m",
        session_id=None,
        session_ids=[],
    )
    return _summary_hit_to_wire("ns", hit)


async def _entity_summary() -> Any:
    """The hit of the summary of the entity `oslo`, as the search's entity leg reads it
    and its assembler serves it."""
    stored = {"entity": "oslo", "content_excerpt": "Oslo: the user's city.", "distance": 0.2}
    (hit,) = await fetch_entity_summaries(
        StubCH(returns=[stored]),
        org="o",
        namespace="ns",
        agent="*",
        user_id="u",
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["oslo"],
    )
    return _summary_hit_to_wire("ns", hit)


# The derived facts an aggregate counts: the object of each, by the memory it was read from.
_PAINTED = {"hall_paint": "hallway", "door_paint": "front door"}


async def _aggregate() -> Any:
    """The hit of a count over the derived facts of `_PAINTED`, as the search's derived
    leg reads them and the search builds its hit: the count and the object of each."""
    counted = {"cnt": len(_PAINTED), "s": None, "a": None, "source_classes": []}
    facts = [
        {"object": painted, "numeric_value": None, "unit": "", "memory_key": key}
        for key, painted in _PAINTED.items()
    ]
    aggregate = await fetch_derived_aggregate(
        _GrabCH([[counted], facts]),
        org="o",
        namespace="ns",
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    assert aggregate is not None
    return _derived_evidence_hit(aggregate | {"op": "count"}, [], namespace="ns")


@pytest.mark.asyncio
async def test_a_sum_names_the_memory_its_unit_was_read_from() -> None:
    """A sum over nine derived facts prints eight of them, and its unit is the ninth's,
    the first that carries one. The hit names that fact's memory beside the eight
    printed. Fails when the hit names the printed facts alone: the answer then prints a
    writer's unit under no key whose delete removes a cached response written from it."""
    facts = [
        {"object": f"trip {n}", "numeric_value": 50.0, "unit": "", "memory_key": f"trip_{n}"}
        for n in range(8)
    ]
    facts.append({"object": "rail", "numeric_value": 0.0, "unit": "euros", "memory_key": "rail"})
    summed = {"cnt": len(facts), "s": 400.0, "a": 44.4, "source_classes": []}
    aggregate = await fetch_derived_aggregate(
        _GrabCH([[summed], facts]),
        org="o",
        namespace="ns",
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    assert aggregate is not None
    hit = _derived_evidence_hit(aggregate | {"op": "sum"}, [], namespace="ns")
    assert "total = 400 euros" in hit.content_excerpt and "rail" not in hit.content_excerpt
    assert hit.derived_from == [*(f"trip_{n}" for n in range(8)), "rail"]
    counted = _derived_evidence_hit(aggregate | {"op": "count"}, [], namespace="ns")
    assert counted.derived_from == [f"trip_{n}" for n in range(8)]


def _chunk(key: str, parent: str, text: str) -> _MemorySearchHit:
    """A chunk hit: a passage of the long value stored under the memory `parent`."""
    return _MemorySearchHit(
        memory_key=key,
        memory_type="episodic",
        content_excerpt=text,
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
        source="chunk",
        parent_memory_key=parent,
        namespace="ns",
    )


def _dated(key: str, text: str, day: str) -> _MemorySearchHit:
    hit = _hit(key, excerpt=text)
    hit.valid_at = day
    return hit


def _replaced(key: str, text: str, by: str) -> _MemorySearchHit:
    """A superseded row as the search serves it to an ask that includes superseded rows:
    it names the row that replaced it (`superseded_by`) and when."""
    hit = _hit(key, excerpt=text)
    hit.status = "superseded"
    hit.superseded_by = by
    hit.superseded_at = "2026-01-05 00:00:00"
    return hit


async def _window(kind: str) -> list[Any]:
    """The hits the search serves an ask of `kind`."""
    if kind == "observation":
        return [await _observation("user_city", "Oslo")]
    if kind == "chunk":
        return [_chunk("chunk:s1:3", "user_bio", "Grew up in Oslo and moved to Bergen.")]
    if kind == "digest":
        return [await _digest()]
    if kind == "row_and_its_observation":
        return [_hit("user_city", excerpt="lives in Oslo"), await _observation("user_city", "Oslo")]
    if kind == "entity_summary":
        return [await _entity_summary()]
    if kind == "aggregate":
        return [await _aggregate()]
    if kind == "record":
        return [_record("")]
    if kind == "record_of_a_memory":
        return [_record("ticket/7")]
    if kind == "session_passage":
        return [_session_passage("")]
    if kind == "date_difference":
        return [_date_difference()]
    return [_hit("m1", excerpt="favorite color: blue"), _hit("m2", excerpt="lives in Oslo")]


async def _beside_the_cited_row(kind: str) -> list[Any]:
    """The memory row an answer cites, then the hits of an ask of `kind`."""
    return [_hit("m1", excerpt="favorite color: blue"), *(await _window(kind))]


# The keys the one cache row of an ask of each kind lists.
_LISTED = {
    "aggregate": ["derived_aggregate", *_PAINTED],
    "observation": ["observation:user_city", "user_city"],
    "chunk": ["chunk:s1:3", "user_bio"],
    "digest": ["summary:s1", "user_city", "user_job"],
    "row_and_its_observation": ["user_city", "observation:user_city"],
    "plain": ["m1", "m2"],
}


@pytest.mark.asyncio
@pytest.mark.usefixtures("digest_sources")
@pytest.mark.parametrize("kind", sorted(_LISTED))
async def test_a_cache_row_lists_the_memory_keys_its_hits_quote(
    prec_env: Any, cache: _Cache, kind: str
) -> None:
    """A window that holds only an observation or a chunk of a memory stores a row that
    lists the memory's key and the hit's own; a window that holds only a session digest
    lists the digest's key and the key of each memory it compressed; a window that holds
    only a derived aggregate lists the aggregate's key and the key of each memory whose
    derived fact it prints; a window that holds the memory's row and its observation lists
    the key once; a window of memory rows lists their keys alone. Fails when a hit that
    prints a memory's text is listed under its own key only: a delete by the memory's key
    then finds no row written from that text."""
    prec_env.hits = await _window(kind)
    out = await _ask(precedents=False)
    await settle()
    assert out.source == "synthesized"
    [(_system, user)] = prec_env.llm.calls
    assert all(str(hit.content_excerpt) in user for hit in prec_env.hits)
    [row] = cache.rows.values()
    assert (row["text"], row["window_keys"]) == (ANSWER, _LISTED[kind])


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.usefixtures("digest_sources")
@pytest.mark.parametrize(
    ("kind", "memory_key"),
    [
        ("aggregate", "door_paint"),
        ("chunk", "user_bio"),
        ("digest", "user_job"),
        ("observation", "user_city"),
    ],
)
async def test_a_delete_by_the_memorys_key_finds_the_row_written_from_its_hit(
    prec_env: Any, cache: _Cache, kind: str, memory_key: str
) -> None:
    """The row an ask stored from an observation or a chunk of a memory, from a digest
    that compressed it or from an aggregate that prints a fact derived from it, put in
    the cache table as stored, is found by `memory.redact`'s own delete for the memory's
    key and by no delete for another key. Fails when the delete's predicate matches no
    key of the row."""
    prec_env.hits = await _window(kind)
    await _ask(precedents=False)
    await settle()
    [row] = cache.rows.values()
    await _redaction_deletes_by(row, memory_key)


async def _redaction_deletes_by(row: dict[str, Any], memory_key: str) -> None:
    """`row`, a cache row as an ask stored it, put in the cache table: `memory.redact`'s
    delete selects it for `memory_key` and not for a key it does not list."""
    table = _StatefulLocalCH(clickhouse_local.ddl("llm_response_cache"))
    await table.execute(
        _INSERT_ROW,
        {
            "model": row["model"],
            "key": row["key"],
            "org": row["org"],
            "namespace": row["namespace"],
            "text": row["text"],
            "keys": row["window_keys"],
        },
    )
    asked_in = {"namespace": row["namespace"], "ch": table}
    assert await redaction.delete_llm_response_cache_by_key("o", "user_name", **asked_in) == 0
    assert await redaction.delete_llm_response_cache_by_key("o", memory_key, **asked_in) == 1
    assert await table.query_all("SELECT key FROM loom.llm_response_cache") == []


@pytest.mark.asyncio
async def test_the_judges_row_lists_the_memory_keys_the_windows_hits_quote(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The consistency judge's verdict is stored under the keys the ask publishes once
    its window is settled. Fails when that list holds an observation under its own key
    alone: a delete by the memory's key then finds no verdict on an answer written from
    the memory's text."""
    monkeypatch.setattr(settings, "memory_ask_consistency_check", True)
    prec_env.hits = await _window("observation")
    _replies(prec_env, "You live in Oslo [observation:user_city].", VERDICT)
    await _ask(consistency="inline", precedents=False)
    await settle()
    [row] = [r for r in cache.rows.values() if r["stage"] == "ask_consistency"]
    assert (row["text"], row["window_keys"]) == (VERDICT, _LISTED["observation"])


@pytest.mark.asyncio
async def test_an_observation_of_a_key_stored_with_white_space_lists_the_key_as_stored(
    prec_env: Any, cache: _Cache
) -> None:
    """The memory an observation repeats is stored under a key that ends with a space.
    The observation's own key is made from that key without the space, and its hit keeps
    the key its leg read. Fails when the row lists a key read back from the observation's
    own: a delete by the stored key matches a listed key whole, so it then finds no row
    written from the memory's text. The hit serves the stored key in `derived_from`."""
    stored = "user_city "
    hit = await _observation(stored, "Oslo")
    assert (hit.memory_key, hit.derived_from) == ("observation:user_city", [stored])
    prec_env.hits = [hit]
    await _ask(precedents=False)
    await settle()
    [row] = cache.rows.values()
    assert (row["text"], row["window_keys"]) == (ANSWER, ["observation:user_city", stored])


@pytest.mark.asyncio
async def test_an_ask_starts_with_no_key_an_earlier_ask_published(prec_env: Any) -> None:
    """A context runs its asks one after the other, and the list of keys an ask
    published stays in it. The next ask empties the list when it starts, so a model call
    it makes before it settles its own window lists none of the earlier ask's keys.
    Here the ask finds nothing and answers without a window: the list is empty after
    it. Fails when an ask starts with the list it found."""
    set_window_keys(["earlier"])
    prec_env.hits = []
    out = await _ask(precedents=False)
    assert out.source != "synthesized" and prec_env.llm.calls == []
    assert current_window_keys() == ()


@pytest.mark.asyncio
async def test_a_decompositions_row_lists_no_key_an_earlier_ask_published(
    prec_env: Any, cache: _Cache
) -> None:
    """The decomposition of a question prints the question alone and runs before its ask
    settles a window, and an earlier ask of the context left its keys in the list. The
    ask empties the list when it starts, so the row stored for the decomposition lists
    no key. Fails when it lists the earlier ask's keys: a delete by one of them would
    then remove a row that holds none of that memory's text."""
    set_window_keys(["earlier"])
    _replies(prec_env, "NONE", ANSWER)
    out = await _ask(decompose="always", precedents=False)
    await settle()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 2
    [row] = [r for r in cache.rows.values() if r["stage"] == "ask_decompose"]
    assert (row["text"], row["window_keys"]) == ("NONE", [])


def _judged(env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The consistency judge reads the answer and the rows it cites."""
    monkeypatch.setattr(settings, "memory_ask_consistency_check", True)
    _replies(env, ANSWER, VERDICT)
    return {"consistency": "inline"}


def _deep_selected(env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The deep pass's selector prints the excerpt of each ranked candidate."""
    monkeypatch.setattr(deep_evidence, "fetch_raw_evidence", _no_source_turns)
    _replies(env, '{"picks": [0]}', ANSWER)
    return {"depth": "raw", "deep_select": "llm"}


def _premise_checked(env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The premise check prints the pinned row `m2` of the window."""
    monkeypatch.setattr(settings, "memory_ask_premise_check", True)
    _pinned(env, cache, monkeypatch, "m2")
    _replies(env, NO_CONFLICT, ANSWER)
    return {}


# The model call an ask makes beside its synthesis, by name: what sets it up, which
# answers the request's fields, and the number of model calls the ask then makes.
_CALLS: dict[str, tuple[Any, int]] = {
    "synthesis_alone": (lambda *_a: {}, 1),
    "judge": (_judged, 2),
    "deep_selector": (_deep_selected, 2),
    "premise_check": (_premise_checked, 2),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("call", sorted(_CALLS))
async def test_a_call_that_prints_memory_rows_with_no_published_key_stays_outside_the_cache(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """A synthesis, the deep pass's selector and the premise check print memory rows, and
    the judge reads an answer a synthesis wrote from them. When their ask has published
    no key, a row stored for one of them would list none, and a delete by a memory's key
    would not find it: each runs outside the cache, and the answer is served. Fails when
    a response is stored under no key."""
    setup, calls = _CALLS[call]
    monkeypatch.setattr(pool, "_publish_window_keys", lambda *rows: None)
    out = await _ask(precedents=False, **setup(prec_env, cache, monkeypatch))
    await settle()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == calls
    assert current_window_keys() == ()
    assert cache.rows == {}


def _record(parent: str) -> Any:
    """The hit of a typed record whose memory is `parent` ('' for a record no memory was
    written for), as the record leg builds it and the search serves it."""
    row = {
        "record_id": "00000000-0000-4000-8000-000000000007",
        "namespace": "ns",
        "schema_name": "ticket",
        "parent_memory_key": parent,
        "record_json": "{}",
        "field_text": "the door sticks",
        "rank_score": 0.9,
        "lexical_score": 1.0,
    }
    (leg_hit,) = _record_hits([row])
    return _served(leg_hit)


def _session_passage(parent: str) -> Any:
    """The hit of a passage of session `s2` whose extraction served the memory `parent`
    first ('' when it served none), as the chunk leg builds it and the search serves it."""
    row = {
        "memory_key": "chunk:s2:0",
        "memory_type": "episodic",
        "content_excerpt": "we talked about the door",
        "content_full": "we talked about the door",
        "parent_memory_key": parent,
        "distance": 0.2,
        "namespace": "ns",
        "agent": "a",
        "user_id": "u",
        "session_id": "s2",
        "parent_classes": ["asserted"],
    }
    asked = SearchQuery(
        org="o",
        namespace="ns",
        scope="private",
        agent="a",
        embedding_model="m",
        query_vec=[0.1],
        top_k=10,
        query_text="door",
    )
    return _served(_chunk_primary_hit(row, asked, set(), set(), boost=0.0, parity=False, alpha=0.5))


def _served(leg_hit: Any) -> Any:
    """A vector-leg hit as the wire hit the search serves."""
    ctx: Any = SimpleNamespace(input=SimpleNamespace(search_mode="semantic"))
    return _wire_hit(ctx, "ns", leg_hit, rank_score=0.8, score_components={}, include_tags=False)


def _date_difference() -> Any:
    """The hit of the interval between the event dates of two memories, as the search
    builds it: the two dates and the days between them, and no text of either memory."""
    span = {"interval_days": 7, "from_date": "2026-01-01", "to_date": "2026-01-08"}
    return _temporal_diff_evidence_hit(span, [], namespace="ns")


# The key a hit of each kind is listed under when no memory's delete removes its text: its
# own, which for a typed record written for a memory is that memory's.
_OWN_KEY = {
    "date_difference": "temporal_diff",
    "record": "record:ticket:00000000-0000-4000-8000-000000000007",
    "record_of_a_memory": "ticket/7",
    "session_passage": "chunk:s2:0",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(_OWN_KEY))
async def test_a_hit_whose_text_no_memorys_delete_removes_is_listed_under_its_own_key(
    prec_env: Any, cache: _Cache, kind: str
) -> None:
    """The interval between two event dates prints no text of a memory, a typed record
    and a passage of a session whose extraction served no memory are rows no memory was
    written for, and a typed record written for a memory is keyed by it. A window that
    holds one stores a row that lists the hit's key alone. Fails when a key is made up
    for one of them, or when its call is kept out of the cache."""
    prec_env.hits = await _window(kind)
    (hit,) = prec_env.hits
    assert hit.memory_key == _OWN_KEY[kind] and not synthesis._unkeyed_hit(hit)
    await _ask(precedents=False)
    await settle()
    [(_system, user)] = prec_env.llm.calls
    assert str(hit.content_excerpt) in user
    [row] = cache.rows.values()
    assert (row["text"], row["window_keys"]) == (ANSWER, [_OWN_KEY[kind]])


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["deep_selector", "judge"])
async def test_a_window_that_holds_an_entity_summary_stores_no_row(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """An entity summary restates the memories about an entity, and its stored row keeps
    the key of none of them, so a row stored from the hit would list a key no memory's
    delete names. The synthesis that prints the hit, the judge of its answer and the deep
    pass's selector, which prints the hit as a candidate, run outside the cache. Fails
    when one of their responses is stored: a delete by the key of a memory the summary
    restates would then find no row written from that text."""
    setup, calls = _CALLS[call]
    prec_env.hits = await _beside_the_cited_row("entity_summary")
    out = await _ask(precedents=False, **setup(prec_env, cache, monkeypatch))
    await settle()
    assert out.answer == ANSWER and len(prec_env.llm.calls) == calls
    summary = str(prec_env.hits[1].content_excerpt)
    printed = sum(summary in user for _system, user in prec_env.llm.calls)
    assert printed == {"deep_selector": 2, "judge": 1}[call], "the selector prints it too"
    assert cache.reads == 0 and cache.rows == {}
    assert [synthesis._unkeyed_hit(hit) for hit in prec_env.hits] == [False, True]


@pytest.mark.asyncio
async def test_the_premise_check_is_cached_beside_an_entity_summary(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The premise check prints the trusted rows of the window and no entity summary, so
    beside one its response is stored under the keys the ask published, while the
    synthesis that prints the summary runs outside the cache. Fails when the check
    leaves the cache with the synthesis, or when the synthesis stores a row."""
    monkeypatch.setattr(settings, "memory_ask_premise_check", True)
    prec_env.hits = await _beside_the_cited_row("entity_summary")
    _pinned(prec_env, cache, monkeypatch, "m1")
    _replies(prec_env, NO_CONFLICT, ANSWER)
    out = await _ask(precedents=False)
    await settle()
    assert out.answer == ANSWER and len(prec_env.llm.calls) == 2
    [row] = cache.rows.values()
    assert (row["stage"], row["text"]) == ("ask_premise", NO_CONFLICT)
    assert sorted(row["window_keys"]) == ["entity_summary:oslo", "m1"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("digest_sources")
async def test_a_hit_serves_the_keys_of_the_memories_it_quotes() -> None:
    """A search serves the keys a digest compressed, the key of the memory row an
    observation repeats and the keys of the memories whose derived facts an aggregate
    lists in the hit's `derived_from`, the field an ask reads the keys a hit quotes from,
    and `context.pack`, which prints no observation, prints them on a digest's and an
    aggregate's line. Fails when the field of a served digest, observation or aggregate is
    empty: a client then cannot tell which memories the hit stands for, and an ask lists
    the hit under its own key alone."""
    quoted = {
        "digest": (await _digest(), ["user_city", "user_job"]),
        "observation": (await _observation("user_city", "Oslo"), ["user_city"]),
        "aggregate": (await _aggregate(), ["hall_paint", "door_paint"]),
    }
    for kind, (hit, keys) in quoted.items():
        assert hit.model_dump()["derived_from"] == keys
        assert synthesis._quoted_keys(hit) == keys
        if kind == "observation":
            continue
        line = _hit_evidence(hit, "ns", group="fact", score=0.5, author="")
        assert f" derived_from={','.join(keys)}" in pack_evidence([line], char_budget=2000).rendered
    assert (await _entity_summary()).derived_from == []


async def _projected(
    monkeypatch: pytest.MonkeyPatch, served: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The chunk rows and the link rows the extraction of session `s2` writes for a
    passage that served the memories `served`."""
    table = SimpleNamespace(insert=AsyncMock(), query_all=AsyncMock(return_value=[]))

    async def embedded(_text: str, _ranges: Any, chunks: list[Any], _embed: Any) -> list[Any]:
        return [SimpleNamespace(written=True, vector=[1.0, 0.0]) for _ in chunks]

    extracted = SimpleNamespace(
        org="o", namespace="ns", agent="a", user_id="u", session_id="s2", source_class=None
    )
    with monkeypatch.context() as during:
        during.setattr("server.core.ch.get_client", lambda: table)
        during.setattr("server.embedding.get_embedder", lambda: SimpleNamespace(model_name="m"))
        during.setattr(chunk_projection, "embed_chunks_of", embedded)
        await chunk_projection.write_memory_chunks(
            extracted,
            [{"role": "user", "content": "we talked about the door"}],
            parent_memory_keys=served,
        )
    written = {call.args[0]: call.args[1] for call in table.insert.call_args_list}
    return written["loom.memory_chunks"], written["loom.memory_chunk_sources"]


@pytest.mark.asyncio
async def test_a_session_passage_that_served_two_memories_lists_the_first(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extraction of a passage served two memories. Its chunk row stores the first as
    its parent, and the link to each is a row of `loom.memory_chunk_sources`, a table the
    chunk leg reads no memory key from. The hit names the parent, and the row an ask
    stores from it lists the passage's key and the parent's: the parent's is the one key
    whose `memory.redact` deletes the passage. Fails when the row lists the passage's key
    alone."""
    (chunk,), links = await _projected(monkeypatch, ["door_note", "door_colour"])
    assert chunk["parent_memory_key"] == "door_note"
    assert [link["memory_key"] for link in links] == ["door_note", "door_colour"]
    prec_env.hits = [_session_passage(chunk["parent_memory_key"])]
    await _ask(precedents=False)
    await settle()
    [row] = cache.rows.values()
    assert (row["text"], row["window_keys"]) == (ANSWER, ["chunk:s2:0", "door_note"])


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_redaction_deletes_a_session_passage_by_its_stored_parent_alone() -> None:
    """The passage of a session whose extraction served two memories, in the chunk table
    as stored: `memory.redact`'s purge for the first memory, the stored parent, deletes
    it, and the purge for the second deletes nothing. No delete by the second memory's
    key removes the passage's text, so a cache row written from the passage need not
    list that key. Fails when the purge for a linked memory deletes the passage while
    the row lists the parent alone."""
    table = _StatefulLocalCH(
        *_PROFILE_TABLES,
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, "
        "chunk_index, content_sha256, content, embedding, embedding_model, parent_memory_key) "
        f"VALUES ('o', 'ns', 'a', 'u', 's2', 0, '{'e' * 64}', 'we talked about the door', "
        "arrayWithConstant(3072, toBFloat16(0)), 'm', 'door_note')",
    )

    async def purged(memory_key: str) -> int:
        scrubs = await redaction.key_derivative_scrubs(
            "o",
            "ns",
            "a",
            "u",
            "-",
            memory_key,
            head_live=False,
            through=None,
            set_chunks_kept=None,
            ch=table,
        )
        return (await redaction.run_scrubs(scrubs, apply=True, ch=table))["loom.memory_chunks"]

    assert await purged("door_colour") == 0
    assert await table.query_all("SELECT content FROM loom.memory_chunks") == [
        {"content": "we talked about the door"}
    ]
    assert await purged("door_note") == 1
    assert await table.query_all("SELECT content FROM loom.memory_chunks") == []


@pytest.fixture
def no_rows_beside_the_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads an ask makes beside its search find no row: no retired row behind a
    chunk or a digest, and no sibling of a hit's key. An ask one of whose reads fails
    serves its answer as a fallback's, which is stored as no precedent."""

    class _NoRows:
        async def query_all(self, _sql: str, params: Any = None, **_kw: Any) -> list[Any]:
            return []

        async def query_one(self, _sql: str, params: Any = None, **_kw: Any) -> Any:
            return None

    monkeypatch.setattr("server.core.ch.get_client", lambda: _NoRows())


@pytest.mark.asyncio
@pytest.mark.usefixtures("digest_sources", "no_rows_beside_the_search")
@pytest.mark.parametrize("kind", ["aggregate", "chunk", "digest", "entity_summary", "observation"])
async def test_no_precedent_is_stored_over_a_hit_that_prints_a_memory_no_window_hit_is_keyed_by(
    prec_env: Any, kind: str
) -> None:
    """A precedent's row lists each hit of its window under the hit's own key, and the
    read that serves a precedent compares that list with the fresh window, so the list
    holds no second key for a hit. A chunk, an observation or a digest of a memory, and an
    aggregate that lists a fact derived from it, quote it under another key, and an entity
    summary restates memories it names none of. In a window where no hit has the key of
    the memory such a hit prints, the answer is served and stored as no precedent. Fails
    when it is stored: `memory.redact`'s delete by the memory's key would then leave a row
    written from that memory's text."""
    prec_env.hits = await _beside_the_cited_row(kind)
    degradations.begin()
    out = await _ask()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    assert degradations.current() == [], "no read of the ask fell back"
    [(_system, user)] = prec_env.llm.calls
    assert all(str(hit.content_excerpt) in user for hit in prec_env.hits)
    assert prec_env.inserts == []
    again = await _ask()
    assert again.source == "synthesized" and len(prec_env.llm.calls) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("digest_sources", "no_rows_beside_the_search")
@pytest.mark.parametrize("window", ["one_hit_two_memories", "two_hits_one_covered"])
async def test_no_precedent_is_stored_when_window_hits_have_the_keys_of_some_quoted_memories(
    prec_env: Any, window: str
) -> None:
    """The key of every memory a hit quotes under another key must be the key of a hit of
    the window. `one_hit_two_memories`: a digest compressed two memories and a hit of the
    window has the key of one. `two_hits_one_covered`: an observation beside the row it
    repeats, and a chunk whose parent memory no hit is keyed by. A delete by the key no hit
    has would not find the precedent, so none is stored. Fails when one quoted key among
    the window's hits is taken for all a hit quotes, or one hit's quoted keys for every
    hit's."""
    if window == "one_hit_two_memories":
        covering = _hit("user_city", excerpt="lives in Oslo")
        prec_env.hits = [*(await _beside_the_cited_row("digest")), covering]
    else:
        prec_env.hits = [
            *(await _beside_the_cited_row("row_and_its_observation")),
            *(await _window("chunk")),
        ]
    prec_env.hashes["user_city"] = "c" * 64
    degradations.begin()
    out = await _ask()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    assert degradations.current() == [], "no read of the ask fell back"
    [(_system, user)] = prec_env.llm.calls
    assert all(str(hit.content_excerpt) in user for hit in prec_env.hits)
    assert prec_env.inserts == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_a_precedent_is_stored_when_the_window_holds_the_row_a_hit_quotes(
    prec_env: Any,
) -> None:
    """A window of the cited memory row, a second memory's row and the observation that
    repeats that second row: the precedent's row lists the second memory under its own
    key, so a delete by it finds the row, and the answer is stored. Fails when a hit that
    quotes a row of its own window keeps the answer out of the precedents."""
    prec_env.hits = await _beside_the_cited_row("row_and_its_observation")
    prec_env.hashes["user_city"] = "c" * 64
    out = await _ask()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    [stored] = prec_env.inserts
    assert sorted(stored["window_keys"]) == ["m1", "observation:user_city", "user_city"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
@pytest.mark.parametrize("kind", sorted(_OWN_KEY))
async def test_a_precedent_is_stored_when_each_window_hit_is_listed_under_its_own_key(
    prec_env: Any, kind: str
) -> None:
    """A window of the cited memory row and a hit whose text no memory's delete removes
    under another key: the answer is stored as a precedent whose row lists both keys.
    Fails when an answer over such a window is kept out of the precedents."""
    prec_env.hits = await _beside_the_cited_row(kind)
    out = await _ask()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    [stored] = prec_env.inserts
    assert sorted(stored["window_keys"]) == sorted(["m1", _OWN_KEY[kind]])


def _four_ranked_rows(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The search ranks four rows and the window takes the first two."""
    env.hits = [
        _hit("m1", excerpt="favorite color: blue"),
        _hit("m2", excerpt="lives in Oslo"),
        _dated("m3", "painted the hallway teal", "2026-01-05"),
        _dated("m4", "repainted the door", "2026-03-09"),
    ]
    monkeypatch.setattr(settings, "memory_ask_context_memories", 2)
    monkeypatch.setattr(settings, "memory_ask_recency_weight", 0.0)


def _twelve_ranked_rows(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The search ranks twelve rows and the window takes the first two. The seventh has
    the key `m 7`, which the prompt's one line does not print."""
    _four_ranked_rows(env, monkeypatch)
    env.hits += [
        _hit(key, excerpt=f"sanded step {step} of the stairs")
        for step, key in enumerate(("m5", "m6", "m 7", "m8", "m9", "m10", "m11", "m12"), 5)
    ]


@pytest.mark.asyncio
async def test_a_synthesis_row_lists_the_rows_its_elision_note_names(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt prints two of four ranked rows and one line for the other two: their
    count, the span of their dates and their keys. Fails when the row lists the window's
    keys alone: a delete by the key of a row the note dates then finds no row written
    from that prompt."""
    _four_ranked_rows(prec_env, monkeypatch)
    await _ask(precedents=False)
    await settle()
    [(_system, user)] = prec_env.llm.calls
    assert (
        "[… 2 more retrieved memories not shown, dated 2026-01-05 to 2026-03-09; "
        "keys: m3, m4. Fetch by key if the answer needs them.]" in user
    )
    assert "painted the hallway teal" not in user and "repainted the door" not in user
    [row] = cache.rows.values()
    assert row["window_keys"] == ["m1", "m2", "m3", "m4"]


@pytest.mark.asyncio
async def test_a_synthesis_row_lists_the_memory_a_chunk_past_the_window_quotes(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chunk ranked past the window is one of the rows the prompt's one line stands
    for. Fails when the row lists the chunk under its own key alone: a delete by its
    parent memory's key then finds no row written from that prompt."""
    _four_ranked_rows(prec_env, monkeypatch)
    prec_env.hits[2] = _chunk("chunk:s1:3", "user_bio", "Grew up in Oslo and moved to Bergen.")
    await _ask(precedents=False)
    await settle()
    [(_system, user)] = prec_env.llm.calls
    assert "2 more retrieved memories not shown" in user and "Grew up in Oslo" not in user
    [row] = cache.rows.values()
    assert row["window_keys"] == ["m1", "m2", "chunk:s1:3", "m4", "user_bio"]


@pytest.mark.asyncio
async def test_the_judges_row_lists_the_ranked_rows_the_synthesis_left_out(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The judge's prompt holds an answer a synthesis wrote from a prompt whose one line
    stood for two ranked rows by their count, dates and keys. The ask publishes one list
    of keys, and the synthesis's row and the judge's row both hold it. Fails when the
    judge's row lists the window's keys alone: a delete by the key of a row that line
    stood for then leaves the verdict on an answer written from that prompt."""
    monkeypatch.setattr(settings, "memory_ask_consistency_check", True)
    _four_ranked_rows(prec_env, monkeypatch)
    _replies(prec_env, ANSWER, VERDICT)
    await _ask(consistency="inline", precedents=False)
    await settle()
    synthesis_prompt, judge_prompt = (user for _system, user in prec_env.llm.calls)
    assert "keys: m3, m4." in synthesis_prompt and ANSWER in judge_prompt
    stored = {row["text"]: row["window_keys"] for row in cache.rows.values()}
    assert stored == {ANSWER: ["m1", "m2", "m3", "m4"], VERDICT: ["m1", "m2", "m3", "m4"]}


@pytest.mark.asyncio
async def test_the_deep_selectors_row_lists_every_candidate_its_prompt_prints(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The selector's prompt prints the excerpt of each ranked candidate, the two the
    window holds and the two past it. Fails when its row lists the window's keys alone:
    it then lists fewer keys than its prompt printed excerpts."""
    _four_ranked_rows(prec_env, monkeypatch)
    monkeypatch.setattr(deep_evidence, "fetch_raw_evidence", _no_source_turns)
    _replies(prec_env, '{"picks": [0]}', ANSWER)
    out = await _ask(depth="raw", deep_select="llm", precedents=False)
    await settle()
    assert out.deep_selector == "llm"
    selection, _synthesis = (user for _system, user in prec_env.llm.calls)
    printed = [line for line in selection.splitlines() if line.startswith("[")]
    assert len(printed) == 4 and "painted the hallway teal" in selection
    [row] = [r for r in cache.rows.values() if r["stage"] == "ask_deep_select"]
    assert (row["text"], row["window_keys"]) == ('{"picks": [0]}', ["m1", "m2", "m3", "m4"])


_PRECEDENTS = "loom.memory_ask_precedents"
# What a precedent stores in `window_sha256` for a ranked row its window leaves out.
NAMED = "named"
_FOUR_LISTED = (["ns"] * 4, ["m1", "m2", "m3", "m4"], [H1, H2, NAMED, NAMED])
# The one line a synthesis prompt prints for the ranked rows its window leaves out.
_LINE = {
    "budget": (
        "[… 1 more retrieved memories not shown; keys: m2. Fetch by key if the answer needs them.]"
    ),
    "window": (
        "[… 2 more retrieved memories not shown, dated 2026-01-05 to 2026-03-09; "
        "keys: m3, m4. Fetch by key if the answer needs them.]"
    ),
}


def _listed(row: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """The three window columns of a stored precedent."""
    return row["window_namespaces"], row["window_keys"], row["window_sha256"]


def _three_rows_over_the_budget(env: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The search ranks three rows with no date. The second is longer than the least
    token budget the wire takes, and the third is short, so the budget keeps the
    first and the third. Answers the ask's fields."""
    env.hits = [
        _hit("m1", excerpt="favorite color: blue"),
        _hit("m2", excerpt=("lives in Oslo. " * 114)[:1700]),
        _hit("m3", excerpt="painted the hallway teal"),
    ]
    env.hashes["m3"] = "c" * 64
    monkeypatch.setattr(settings, "memory_ask_recency_weight", 0.0)
    return {"token_budget": 256}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
@pytest.mark.parametrize("left_out_by", ["budget", "window"])
async def test_a_precedent_lists_the_ranked_rows_its_window_leaves_out(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, left_out_by: str
) -> None:
    """The prompt prints one line for the ranked rows its window leaves out, past the
    window (`window`) or trimmed by the token budget (`budget`). The cache row lists
    their keys, and the precedent lists them too: under the namespace each row is stored
    in, with `named` where a row of the window holds its content hash. Fails when the
    precedent lists its window alone."""
    asked: dict[str, Any] = {}
    if left_out_by == "window":
        _four_ranked_rows(prec_env, monkeypatch)
    else:
        asked = _three_rows_over_the_budget(prec_env, monkeypatch)
    degradations.begin()
    out = await _ask(**asked)
    await settle()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    assert degradations.current() == [], "no read of the ask fell back"
    [(_system, user)] = prec_env.llm.calls
    assert _LINE[left_out_by] in user
    left_out = [prec_env.hits[1]] if left_out_by == "budget" else prec_env.hits[-2:]
    assert all(str(hit.content_excerpt) not in user for hit in left_out)
    [row] = cache.rows.values()
    [stored] = prec_env.inserts
    assert stored["cited_keys"] == ["m1"]
    if left_out_by == "window":
        assert row["window_keys"] == ["m1", "m2", "m3", "m4"]
        assert _listed(stored) == _FOUR_LISTED
    else:
        assert "painted the hallway teal" in user
        assert out.context_trimmed == 1
        assert row["window_keys"] == ["m1", "m2", "m3"]
        assert _listed(stored) == (["ns"] * 3, ["m1", "m2", "m3"], [H1, NAMED, "c" * 64])


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_a_precedent_lists_every_row_outside_its_window_past_the_keys_its_line_prints(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twelve ranked rows and a window of two. The prompt's one line prints eight keys of
    the ten rows the window leaves out and the mark that more follow, and no `m 7`, a key
    the label rule rewrites. The precedent lists all ten rows under `named`, `m 7` under
    its key as stored, and the cache row lists the same keys. Fails when the precedent
    lists the rows whose keys the line prints alone."""
    _twelve_ranked_rows(prec_env, monkeypatch)
    outside = [hit.memory_key for hit in prec_env.hits[2:]]
    degradations.begin()
    out = await _ask()
    await settle()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    assert degradations.current() == [], "no read of the ask fell back"
    [(_system, user)] = prec_env.llm.calls
    assert (
        "[… 10 more retrieved memories not shown, dated 2026-01-05 to 2026-03-09; "
        "keys: m3, m4, m5, m6, m8, m9, m10, m11, …. Fetch by key if the answer needs them.]"
    ) in user
    assert "m 7" not in user
    assert all(str(hit.content_excerpt) not in user for hit in prec_env.hits[2:])
    [row] = cache.rows.values()
    assert row["window_keys"] == ["m1", "m2", *outside]
    listed = sorted(row["window_keys"])
    [stored] = prec_env.inserts
    assert _listed(stored) == (
        ["ns"] * 12,
        listed,
        [{"m1": H1, "m2": H2}.get(key, NAMED) for key in listed],
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_a_precedent_lists_a_row_outside_its_window_under_the_namespace_it_is_stored_in(
    prec_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fourth ranked row is stored in the namespace `b`, and the ask reads `ns` and
    `b`. The precedent lists it under `b`, by the rule a row of the window is identified
    by, and the third under `ns`. Fails when a row outside the window is listed under the
    request's namespace whatever namespace it is stored in: a `namespace` erasure of `b`
    then selects no precedent by that row."""
    _four_ranked_rows(prec_env, monkeypatch)
    _stored_in(prec_env.hits[3], "b")
    _fan_out(monkeypatch, "ns", "b")
    out = await _ask(namespace_scope="all_mine")
    assert out.source == "synthesized"
    [stored] = prec_env.inserts
    assert _listed(stored) == (
        ["b", "ns", "ns", "ns"],
        ["m4", "m1", "m2", "m3"],
        [NAMED, H1, H2, NAMED],
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
@pytest.mark.parametrize("left_out_by", ["budget", "window"])
async def test_no_precedent_is_stored_when_the_key_does_not_read_a_row_the_window_leaves_out(
    prec_env: Any, monkeypatch: pytest.MonkeyPatch, left_out_by: str
) -> None:
    """The ask reads `ns`, and a ranked row stored in the namespace `b` is left out of
    the window: the last row, past the window (`window`), or the long row the token
    budget leaves out (`budget`). The prompt stands for that row with its one line,
    the scopes the key was hashed from do not read it, and no answer is stored: the
    same ask, sent again, is synthesized.
    Fails when the store reads the rows of the window alone against those scopes, or the
    ranked rows past the window's size in place of the rows the settled window leaves
    out."""
    asked: dict[str, Any] = {}
    if left_out_by == "window":
        _four_ranked_rows(prec_env, monkeypatch)
        outside = -1
    else:
        asked = _three_rows_over_the_budget(prec_env, monkeypatch)
        outside = 1  # the long row the budget leaves out
    _stored_in(prec_env.hits[outside], "b")
    degradations.begin()
    out = await _ask(**asked)
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    assert degradations.current() == [], "no read of the ask fell back"
    if left_out_by == "budget":
        assert out.context_trimmed == 1
    [(_system, user)] = prec_env.llm.calls
    assert _LINE[left_out_by] in user
    assert prec_env.inserts == []
    again = await _ask(**asked)
    assert again.source == "synthesized" and len(prec_env.llm.calls) == 2
    assert prec_env.inserts == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
@pytest.mark.parametrize(("index", "key"), [(6, "m 7"), (11, "m12")], ids=["seventh", "twelfth"])
async def test_no_precedent_is_stored_when_the_key_does_not_read_a_row_the_line_does_not_name(
    prec_env: Any, monkeypatch: pytest.MonkeyPatch, index: int, key: str
) -> None:
    """The ask reads `ns`, and of the ten rows the window leaves out one is stored in the
    namespace `b`: the seventh ranked row, with the key `m 7`, or the twelfth and last,
    `m12`. The prompt's one line prints eight keys and not that one, the scopes the
    precedent's key was hashed from do not read the row, and no answer is stored. Fails
    when the store reads against those scopes only the rows whose keys the line prints,
    only the last row the window leaves out, or only the first eight of them."""
    _twelve_ranked_rows(prec_env, monkeypatch)
    _stored_in(prec_env.hits[index], "b")
    assert prec_env.hits[index].memory_key == key
    degradations.begin()
    out = await _ask()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    assert degradations.current() == [], "no read of the ask fell back"
    [(_system, user)] = prec_env.llm.calls
    assert "keys: m3, m4, m5, m6, m8, m9, m10, m11, …." in user and key not in user
    assert prec_env.inserts == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_no_precedent_is_stored_over_a_superseded_row_of_another_namespace_a_later_leg_ranks(
    prec_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A question of two parts searches its second part on its own. That search ranks a
    superseded row stored in the namespace `b`, which the ask does not read, ahead of a
    row of `ns`. The ask does not include superseded rows, so the window keeps the row
    of `ns` and not the superseded one, and the prompt's one line stands for it by its
    key. The scopes the precedent's key was hashed from do not read that row, and no
    answer is stored. Fails when the store reads against those scopes the ranked rows
    past the window's size in place of the rows the settled window leaves out, or when
    the line leaves out a row the last pass over superseded rows dropped."""
    old = _stored_in(_hit("m9", excerpt="lived in Bergen"), "b")
    old.status = "superseded"
    later = [old, _hit("m3", excerpt="painted the hallway teal")]
    prec_env.hashes["m3"] = "c" * 64
    queries: list[str] = []

    async def search(search_input: Any) -> Any:
        queries.append(search_input.query)
        return _search_output(list(prec_env.hits if len(queries) == 1 else later))

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    monkeypatch.setattr(settings, "memory_ask_recency_weight", 0.0)
    question = "What is my favorite color? Also, where do I live?"
    degradations.begin()
    out = await _ask(query=question)
    assert queries == [question, "where do I live?"]
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    assert degradations.current() == [], "no read of the ask fell back"
    [(_system, user)] = prec_env.llm.calls
    assert "keys: m9." in user and "painted the hallway teal" in user
    assert "lived in Bergen" not in user
    assert prec_env.inserts == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
@pytest.mark.parametrize(
    ("reader", "label", "is_stored"),
    [("other", None, False), ("holder", (8, (), ()), False), ("holder", (7, (), ()), True)],
    ids=["shadow_unread", "set_unread", "set_read"],
)
async def test_a_labelled_row_the_window_leaves_out_is_read_against_the_label_scopes_of_the_key(
    two_readers: Any, monkeypatch: pytest.MonkeyPatch, reader: str, label: Any, is_stored: bool
) -> None:
    """Three ranked rows and a window of two, the third a chunk stored in the shadow
    `ns~derived`, which the prompt stands for with its one line. No answer is stored for
    a reader whose scope reads no shadow (`shadow_unread`), nor for a reader of label set
    7 of that shadow when the chunk's leg read set 8 (`set_unread`). For that reader and
    a chunk of set 7 the answer is stored and lists the chunk under `named`
    (`set_read`). Fails when the store reads the rows of the window alone against the
    label scopes of the key, or refuses every labelled row a window leaves out."""
    env = two_readers
    env.reader = reader
    env.rows[reader].append(("ns", "m2", H2))
    chunk = _stored_in(_hit("chunk:s1:0", excerpt="the launch moves to May"), "ns~derived")
    chunk.source = "chunk"
    if label is not None:
        chunk._row_label = label
    env.hits = [
        _hit("m1", excerpt="favorite color: blue"),
        _hit("m2", excerpt="lives in Oslo"),
        chunk,
    ]
    monkeypatch.setattr(settings, "memory_ask_context_memories", 2)
    monkeypatch.setattr(settings, "memory_ask_recency_weight", 0.0)
    out = await _ask()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    [(_system, user)] = env.llm.calls
    assert "keys: chunk:s1:0." in user
    if not is_stored:
        assert env.inserts == []
        return
    [stored] = env.inserts
    namespaces, keys, hashes = _listed(stored)
    assert dict(zip(zip(namespaces, keys, strict=True), hashes, strict=True)) == {
        ("ns", "m1"): H1,
        ("ns", "m2"): H2,
        ("ns~derived", "chunk:s1:0"): NAMED,
    }


def test_a_key_outside_the_window_is_listed_once_under_each_namespace_it_is_stored_in() -> None:
    """Two ranked rows the window leaves out hold the key `m3`, one stored in `b`: the
    precedent lists the key under `b` and under `ns`, once each. Fails when a key is
    listed under the namespace of the first row that holds it alone."""
    rows = [_hit("m3", excerpt="painted the hallway teal") for _ in range(3)]
    _stored_in(rows[0], "b")
    assert synthesis._listed_outside(rows, "ns") == [("b", "m3"), ("ns", "m3")]


@pytest.mark.asyncio
@pytest.mark.usefixtures("digest_sources", "no_rows_beside_the_search")
@pytest.mark.parametrize("kind", ["chunk", "digest"])
async def test_a_precedent_lists_the_memories_a_hit_past_its_window_quotes(
    prec_env: Any, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A chunk or a session digest ranked past the window is listed under its own key and
    under the key of each memory it quotes, as the cache row lists it: the memory a
    chunk's passage was cut from (`parent_memory_key`) and the memories a digest
    compressed (`derived_from`). Fails when the precedent lists a row outside its window
    under the row's own key alone: a delete by the key of a memory the row quotes then
    selects no precedent by that row."""
    _four_ranked_rows(prec_env, monkeypatch)
    [prec_env.hits[2]] = await _window(kind)
    degradations.begin()
    out = await _ask()
    assert out.source == "synthesized"
    assert degradations.current() == [], "no read of the ask fell back"
    listed = sorted(["m1", "m2", "m4", *_LISTED[kind]])
    [stored] = prec_env.inserts
    assert _listed(stored) == (
        ["ns"] * len(listed),
        listed,
        [{"m1": H1, "m2": H2}.get(key, NAMED) for key in listed],
    )


async def _by_redaction(ch: Any, key: str) -> int:
    return await redaction.delete_ask_precedents_by_key("o", key, namespace="ns", ch=ch)


async def _by_namespace(ch: Any, namespace: str) -> int:
    return await steps_graph.delete_ask_precedents_by_namespace("o", namespace, ch=ch)


async def _by_listed_keys(ch: Any, keys: list[str]) -> int:
    """The delete of a `user_id` erasure's precedent steps, over one slice of keys."""
    return await mutations.delete_scoped(
        _PRECEDENTS, org="o", scope_where=predicates.PRECEDENT_KEYS_IN, params={"keys": keys}, ch=ch
    )


async def _by_purged_key(ch: Any, namespace: str, keys: tuple[str, ...] = ("m3",)) -> int:
    """The predicate of a decision purge's precedent delete, for `keys` (the key `m3`
    when none is given) purged in `namespace`, counted and sent as `_by_listed_keys`
    sends its own."""
    [where] = [where for table, where in decision_purge._AFTER_GRAPH if table == _PRECEDENTS]
    return await mutations.delete_scoped(
        _PRECEDENTS, org="o", scope_where=where, params={"ns": namespace, "keys": list(keys)}, ch=ch
    )


# Each delete that selects a precedent by what it lists, with a value no row of the ask
# has and then one of a ranked row the window leaves out: the key `m3`, stored in `ns`, or
# the namespace `b`, which `m4` is stored in. The decision purge's predicate binds `m3`
# beside the namespace a precedent was asked in: `a`, then `ns`.
_DELETES: dict[str, tuple[Any, Any, Any]] = {
    "decision_purge": (_by_purged_key, "a", "ns"),
    "namespace_erasure": (_by_namespace, "a", "b"),
    "redaction": (_by_redaction, "user_name", "m3"),
    "user_erasure": (_by_listed_keys, ["m9"], ["m3", "observation:m3"]),
}


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
@pytest.mark.parametrize("delete", sorted(_DELETES))
async def test_a_delete_by_the_key_of_a_row_outside_the_window_finds_the_precedent(
    prec_env: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, delete: str
) -> None:
    """The precedent an ask stored over four ranked rows and a window of two, put in the
    precedents table as stored: `memory.redact`'s delete and the key predicate of a
    `user_id` erasure's precedent steps select it by the key of a row the window leaves
    out, a `namespace` erasure's step by the namespace such a row is stored in, and the
    predicate of a decision purge's precedent delete by such a key and the namespace the
    precedent was asked in. None selects it by a key or a namespace it does not hold.
    Fails when the precedent lists its window alone, or lists a row outside it under the
    request's namespace."""
    send, absent, listed = _DELETES[delete]
    _four_ranked_rows(prec_env, monkeypatch)
    _stored_in(prec_env.hits[3], "b")
    _fan_out(monkeypatch, "ns", "b")
    await _ask(namespace_scope="all_mine")
    [stored] = prec_env.inserts
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("memory_ask_precedents"))
    await ch.insert(_PRECEDENTS, [stored])
    [row] = await ch.query_all(
        f"SELECT namespace, window_namespaces, window_keys FROM {_PRECEDENTS}"
    )
    assert row == {
        "namespace": "ns",
        "window_namespaces": ["b", "ns", "ns", "ns"],
        "window_keys": ["m4", "m1", "m2", "m3"],
    }
    assert await send(ch, absent) == 0
    assert await send(ch, listed) == 1
    assert await ch.query_all(f"SELECT precedent_key FROM {_PRECEDENTS}") == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_a_repeat_is_served_from_a_precedent_that_lists_rows_outside_its_window(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read that serves a precedent compares the rows that hold a content hash and
    no other, so the rows listed beside the window change neither which ask a precedent
    answers nor when it is served: the repeat is served while the window stands, with a
    fifth row ranked past it and with the fourth no longer ranked. A reuse writes the
    list again. Fails when the read compares a row listed under `named`, or when a reuse
    writes the window's rows alone."""
    _four_ranked_rows(prec_env, monkeypatch)
    await _ask()
    await settle()
    [stored] = prec_env.inserts
    assert _listed(stored) == _FOUR_LISTED
    again = await _ask()
    assert (again.source, again.memory_keys) == ("precedent", ["m1"])
    reused = prec_env.inserts[-1]
    assert (reused["reuse_count"], _listed(reused)) == (1, _FOUR_LISTED)
    prec_env.hits.append(_dated("m5", "sanded the stairs", "2026-04-02"))
    assert (await _ask()).source == "precedent"
    prec_env.hits = [hit for hit in prec_env.hits if hit.memory_key != "m4"]
    assert (await _ask()).source == "precedent"
    assert len(prec_env.llm.calls) == 1
    assert _listed(prec_env.inserts[-1]) == _FOUR_LISTED


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_a_precedent_that_lists_its_window_alone_is_served(
    prec_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored row that lists the two rows of its window and no row beside them, as a
    build that lists the window alone stores it, is served to the next ask. Fails when
    the read asks a stored row to list the ranked rows outside its window."""
    _four_ranked_rows(prec_env, monkeypatch)
    await _ask()
    [stored] = prec_env.inserts
    row = prec_env.stored[stored["precedent_key"]]
    for column in ("window_namespaces", "window_keys", "window_sha256"):
        row[column] = row[column][:2]
    assert _listed(row) == (["ns", "ns"], ["m1", "m2"], [H1, H2])
    again = await _ask()
    assert again.source == "precedent" and len(prec_env.llm.calls) == 1


def _beside_a_replaced_row() -> list[Any]:
    """The memory row an answer cites, then the superseded row `m2`, which names `m7` as
    the row that replaced it. No hit has the key `m7`."""
    return [_hit("m1", excerpt="favorite color: blue"), _replaced("m2", "lives in Oslo", "m7")]


# The line a synthesis prompt prints for the superseded row `m2`, from its key to the start
# of its fence.
_REPLACED_LINE = "[m2] (semantic) [superseded 2026-01-05; replaced by m7] <<memory m2 "


@pytest.mark.asyncio
async def test_a_cache_row_lists_the_row_that_replaced_a_superseded_hit(
    prec_env: Any, cache: _Cache
) -> None:
    """An ask that includes superseded rows ranks one, and its line names the row that
    replaced it by key. The cache row lists that key beside the keys of the window's two
    rows. Fails when a superseded hit is listed under its own key alone."""
    prec_env.hits = _beside_a_replaced_row()
    out = await _ask(include_superseded=True, precedents=False)
    await settle()
    assert out.source == "synthesized"
    [(_system, user)] = prec_env.llm.calls
    assert _REPLACED_LINE in user
    [row] = cache.rows.values()
    assert (row["text"], row["window_keys"]) == (ANSWER, ["m1", "m2", "m7"])


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_no_precedent_is_stored_over_a_superseded_hit_whose_successor_no_window_hit_is_keyed_by(
    prec_env: Any,
) -> None:
    """A precedent lists each hit of its window under the hit's own key alone, and the
    line of a superseded hit names the row that replaced it. In a window where no hit has
    that row's key the answer is served and stored as no precedent, as for a chunk whose
    parent memory no hit of the window is keyed by, and the same ask sent again is
    synthesized again. Fails when a superseded hit is listed under its own key alone."""
    prec_env.hits = _beside_a_replaced_row()
    degradations.begin()
    out = await _ask(include_superseded=True)
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    assert degradations.current() == [], "no read of the ask fell back"
    [(_system, user)] = prec_env.llm.calls
    assert _REPLACED_LINE in user
    assert prec_env.inserts == []
    again = await _ask(include_superseded=True)
    assert again.source == "synthesized" and len(prec_env.llm.calls) == 2


def _a_replaced_row_and_the_row_that_replaced_it(env: Any) -> None:
    """The window of `_beside_a_replaced_row` with the row `m7` as its third hit."""
    env.hits = [*_beside_a_replaced_row(), _hit("m7", excerpt="lives in Bergen")]
    env.hashes["m7"] = "c" * 64


# What a precedent over that window lists for `m1`, the superseded `m2` and `m7`.
_REPLACED_HASHES = [H1, row_sha256(H2, "m7 2026-01-05"), "c" * 64]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_a_precedent_is_stored_when_the_window_holds_the_row_that_replaced_a_hit(
    fast_env: Any,
) -> None:
    """The same window with the row `m7` as its third hit: the precedent lists the row
    that replaced `m2` under its own key, with its content hash, and `m2` under the hash
    of its content hash, the row that replaced it and the day it was replaced. The same
    ask sent again is served from it before retrieval, and a third time after a
    retrieval, with no model call. Fails when a superseded hit keeps an answer out of
    the precedents whatever its window holds, when a superseded row is listed under its
    content hash alone, or when two reads of one unmoved row give two hashes."""
    _a_replaced_row_and_the_row_that_replaced_it(fast_env)
    out = await _ask(include_superseded=True)
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    [stored] = fast_env.inserts
    assert _listed(stored) == (["ns"] * 3, ["m1", "m2", "m7"], _REPLACED_HASHES)
    again = await _ask(include_superseded=True)
    assert (again.source, again.route_reason) == ("precedent", "precedent:unmoved:reused=1")
    assert fast_env.searches == 1
    fast_env.marks["ns"] = stored["retrieved_at"].replace(tzinfo=UTC)
    third = await _ask(include_superseded=True)
    assert (third.source, third.route_reason) == ("precedent", "precedent:reused=2")
    assert fast_env.searches == 2 and len(fast_env.llm.calls) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
@pytest.mark.parametrize("read", ["after_retrieval", "before_retrieval"])
@pytest.mark.parametrize(
    "move", ["another_day", "replaced_by_another_row", "successor_superseded", "superseded"]
)
async def test_a_stored_answer_is_synthesized_again_once_the_state_of_a_window_row_moves(
    fast_env: Any, move: str, read: str
) -> None:
    """A stored answer is served again only while each row of its window has the hash it
    was stored with. `superseded`: a row of the window is superseded. The other three
    start from a window of a superseded row and the row that replaced it: `another_day`,
    the superseded row names another day, `replaced_by_another_row`, the superseded row
    names another row, and `successor_superseded`, the row that replaced it is superseded
    in turn. The same ask is then synthesized again, by the read before retrieval and,
    once a write has marked the namespace, by the check after it. Under `another_day` the
    window holds the row that replaced the superseded row, so the new answer is stored
    over the precedent, with the hash of the superseded row's state on that day. Fails
    when a row of a window is compared by its content hash alone, or a superseded row
    without the day it names."""
    if move != "superseded":
        _a_replaced_row_and_the_row_that_replaced_it(fast_env)
    first = await _ask(include_superseded=True)
    assert first.source == "synthesized"
    [stored] = fast_env.inserts
    if move == "successor_superseded":
        fast_env.hits[2] = _replaced("m7", "lives in Bergen", "m8")
    elif move == "another_day":
        fast_env.hits[1].superseded_at = "2026-02-03 00:00:00"
    else:
        by = "m7" if move == "superseded" else "m8"
        fast_env.hits[1] = _replaced("m2", "lives in Oslo", by)
    if read == "after_retrieval":
        fast_env.marks["ns"] = stored["retrieved_at"].replace(tzinfo=UTC)
    again = await _ask(include_superseded=True)
    assert again.source == "synthesized"
    assert len(fast_env.llm.calls) == 2 and fast_env.searches == 2
    if move == "another_day":
        [_first, newest] = fast_env.inserts
        assert newest["window_sha256"] == [H1, row_sha256(H2, "m7 2026-02-03"), "c" * 64]
    else:
        assert fast_env.inserts == [stored]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_a_precedent_that_lists_a_superseded_row_under_its_content_hash_is_stored_again(
    fast_env: Any,
) -> None:
    """A stored row that lists the superseded row of its window under the row's content
    hash, as a build that hashes no state of a row stores it: the same ask is synthesized
    once more, the new answer is stored over the row with the hash of the superseded
    row's state, and the next ask is served from it. Fails when a superseded row listed
    under its content hash alone is served, or when the answer synthesized again is not
    stored over it."""
    _a_replaced_row_and_the_row_that_replaced_it(fast_env)
    await _ask(include_superseded=True)
    [stored] = fast_env.inserts
    assert stored["window_sha256"] == _REPLACED_HASHES
    # A new list: the stand-in keeps a shallow copy of each insert.
    fast_env.stored[stored["precedent_key"]]["window_sha256"] = [H1, H2, "c" * 64]
    again = await _ask(include_superseded=True)
    assert again.source == "synthesized" and len(fast_env.llm.calls) == 2
    assert len(fast_env.inserts) == 2
    newest = fast_env.inserts[-1]
    assert (newest["window_sha256"], newest["reuse_count"]) == (_REPLACED_HASHES, 0)
    third = await _ask(include_superseded=True)
    assert third.source == "precedent" and len(fast_env.llm.calls) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_no_precedent_is_stored_over_a_window_key_the_read_answers_no_row_for(
    prec_env: Any,
) -> None:
    """The read of a window's rows answers no row for the key `m2`, as for a row past its
    expiry or its stated validity: the answer is served and stored as no precedent, and
    the same ask sent again is synthesized again. Fails when the store lists the pairs
    its read answered alone."""
    del prec_env.hashes["m2"]
    degradations.begin()
    out = await _ask()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    assert degradations.current() == [], "no read of the ask fell back"
    assert prec_env.inserts == []
    again = await _ask()
    assert again.source == "synthesized" and len(prec_env.llm.calls) == 2
    assert prec_env.inserts == []


def _a_replaced_row_past_the_window(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The search ranks four rows and the window takes the first two. The third is
    superseded and names `m7` as the row that replaced it; no hit has the key `m7`."""
    _four_ranked_rows(env, monkeypatch)
    env.hits[2] = _replaced("m3", "painted the hallway teal", "m7")


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
async def test_a_precedent_lists_the_row_that_replaced_a_superseded_hit_past_its_window(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A superseded row ranked past the window is one of the rows the prompt's one line
    stands for. The precedent lists it under its own key and under the key of the row
    that replaced it, both under `named` with the namespace the superseded row is stored
    in, as it lists the memories such a row quotes, and the cache row lists the same
    keys. Fails when a row outside the window is listed without the row that replaced
    it."""
    _a_replaced_row_past_the_window(prec_env, monkeypatch)
    degradations.begin()
    out = await _ask(include_superseded=True)
    await settle()
    assert out.source == "synthesized"
    assert degradations.current() == [], "no read of the ask fell back"
    [(_system, user)] = prec_env.llm.calls
    assert "keys: m3, m4." in user and "painted the hallway teal" not in user
    [row] = cache.rows.values()
    assert row["window_keys"] == ["m1", "m2", "m3", "m4", "m7"]
    [stored] = prec_env.inserts
    assert _listed(stored) == (
        ["ns"] * 5,
        ["m1", "m2", "m3", "m4", "m7"],
        [H1, H2, NAMED, NAMED, NAMED],
    )


def test_the_row_that_replaced_a_hit_past_the_window_is_listed_under_the_hits_namespace() -> None:
    """A superseded row the window leaves out is stored in the namespace `b`, and the ask
    reads `ns`: its key and the key of the row that replaced it are both listed under
    `b`. Fails when the row that replaced it is listed under the request's namespace."""
    row = _stored_in(_replaced("m3", "painted the hallway teal", "m7"), "b")
    assert synthesis._listed_outside([row], "ns") == [("b", "m3"), ("b", "m7")]


# Each delete that selects a precedent by a key it lists, for the key `m7` in `ns`.
_BY_THE_SUCCESSOR: dict[str, Any] = {
    "decision_purge": lambda ch: _by_purged_key(ch, "ns", ("m7",)),
    "redaction": lambda ch: _by_redaction(ch, "m7"),
    "user_erasure": lambda ch: _by_listed_keys(ch, ["m7"]),
}


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.usefixtures("no_rows_beside_the_search")
@pytest.mark.parametrize("delete", sorted(_BY_THE_SUCCESSOR))
async def test_a_delete_by_the_key_of_the_row_that_replaced_a_hit_finds_the_cache_row_and_the_precedent(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, delete: str
) -> None:
    """The precedent an ask stored over four ranked rows, the third superseded and past
    the window, put in the precedents table as stored: `memory.redact`'s delete, the key
    predicate of a `user_id` erasure's precedent steps and the predicate of a decision
    purge's precedent delete each select it by the key of the row that replaced the
    superseded row. The cache row an ask stored over a window that holds a superseded
    row, put in the cache table as stored, is selected by `memory.redact`'s delete for
    that key and not for a key it does not list; a decision purge sends no statement on
    the cache table. Fails when a superseded hit is listed under its own key alone."""
    if delete == "redaction":
        prec_env.hits = _beside_a_replaced_row()
        await _ask(include_superseded=True, precedents=False)
        await settle()
        [row] = cache.rows.values()
        await _redaction_deletes_by(row, "m7")
    _a_replaced_row_past_the_window(prec_env, monkeypatch)
    await _ask(include_superseded=True)
    [stored] = prec_env.inserts
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("memory_ask_precedents"))
    await ch.insert(_PRECEDENTS, [stored])
    [listed] = await ch.query_all(f"SELECT window_keys FROM {_PRECEDENTS}")
    assert listed == {"window_keys": ["m1", "m2", "m3", "m4", "m7"]}
    assert await _BY_THE_SUCCESSOR[delete](ch) == 1
    assert await ch.query_all(f"SELECT precedent_key FROM {_PRECEDENTS}") == []


# The text of the five memories an ask over code ranks. `m4` holds a code link whose code
# changed after the memory was written, so the note on code that moved names it.
_TEXT = {
    "m1": "favorite color: blue",
    "m2": "lives in Oslo",
    "m3": "painted the hallway teal",
    "m4": "the reader retries twice",
    "m5": "repainted the door",
}
_NOTE_LINE = "memory [m4] is about DB::Reader::read, which changed after it was written"


def _ranked(key: str, cosine: float = 0.8, **fields: Any) -> _MemorySearchHit:
    """The memory `key` as the search ranks it at `cosine`, with the code links the
    search read for it: one whose code changed for `m4`, none for the others."""
    hit = _hit(key, excerpt=_TEXT[key]).model_copy(
        update={"similarity": cosine, "distance": 1.0 - cosine, "rank_score": cosine, **fields}
    )
    hit._code_links = [_link(key, "changed")] if key == "m4" else []
    return hit


@pytest.fixture
def code_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """A code index the caller may read is bound to the ask. Of the four grounding steps
    the note on code that moved alone is on, and it is written from the links each hit
    carries, so no step reads the code index."""

    async def target(*_a: Any) -> tuple[str, str]:
        return "o", "code-a"

    monkeypatch.setattr(code_grounding, "_authorized_code_target", target)
    for step in ("pr_temporal_gate", "code_enrichment", "pr_grounding"):
        monkeypatch.setattr(settings, f"memory_ask_{step}", False)
    monkeypatch.setattr(settings, "memory_ask_code_staleness", True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("code_bound")
@pytest.mark.parametrize("dropped_by", ["knee", "budget", "superseded"])
async def test_the_published_keys_hold_a_memory_the_note_names_and_the_window_drops(
    monkeypatch: pytest.MonkeyPatch, dropped_by: str
) -> None:
    """The note on code that moved names `m4`, and a later pass over the pool leaves `m4`
    out of the window: the knee (`window_rel_floor`), which cuts the row far below the
    best one; the token budget, which keeps the first row; or the final pass over
    superseded rows. Under each the keys the ask publishes for its cached model calls
    hold `m4`, and the settled window is not one a precedent lists by its hits' own keys.
    The rows a precedent lists beside its window (`_listed_outside`) hold `m4` where the
    budget or the final pass drops it, and not where the knee cuts it. Fails when the
    published keys lack a memory the note names, or when a window whose note names a
    memory no hit has passes for one listed by its hits' own keys."""
    named = _ranked(
        "m4",
        0.1 if dropped_by == "knee" else 0.9,
        status="superseded" if dropped_by == "superseded" else "",
    )
    rows = [_ranked("m1", 0.9), _ranked("m2", 0.9), _ranked("m3", 0.9), named]

    async def none_retired(*_a: Any, **_k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(pool, "superseded_rows_for_pool", none_retired)
    if dropped_by != "superseded":
        monkeypatch.setattr(pool, "_drop_superseded", lambda _input: False)
    monkeypatch.setattr(settings, "memory_ask_relevance_gate_min_keep", 2)
    asked = "how does the reader read"
    run = pool._AskRun(
        search_input=MemorySearchInput(org="o", namespace="ns", query=asked),
        question=asked,
        query_text=asked,
        settings=settings,
        target_k=len(rows),
        window=len(rows),
        recency_weight=0.0,
        held_out=True,
        ranked=list(rows),
        synth_pool=list(rows),
    )
    set_window_keys(())
    await pool._ground_and_cut(run, window_rel_floor=0.8 if dropped_by == "knee" else None)
    await pool._settle_window(run, token_budget=1 if dropped_by == "budget" else None)
    note = run.memories[0]
    assert note.memory_key == "code:staleness" and _NOTE_LINE in note.content_excerpt
    assert "m4" not in [m.memory_key for m in run.memories]
    assert "m4" in current_window_keys()
    assert not synthesis._listed_by_their_own_keys(run.memories)
    outside = synthesis._listed_outside(pool._omitted_rows(run), "ns")
    assert [ns for ns, key in outside if key == "m4"] == ([] if dropped_by == "knee" else ["ns"])


def _five_ranked(env: Any, *, far_below: bool) -> None:
    """The search ranks the five memories of `_TEXT`, `m4` far below the others when
    `far_below`, and the store holds a row for each."""
    env.hits = [_ranked(key, 0.1 if far_below and key == "m4" else 0.8) for key in _TEXT]
    env.hashes |= {"m3": "c" * 64, "m4": "d" * 64, "m5": "e" * 64}


@pytest.mark.asyncio
@pytest.mark.usefixtures("code_bound", "no_rows_beside_the_search")
async def test_an_ask_whose_note_names_a_memory_the_knee_cut_lists_it_and_stores_no_precedent(
    prec_env: Any, cache: _Cache
) -> None:
    """An ask with the response cache and the precedents on ranks five memories, and its
    knee (`window_rel_floor`) cuts `m4`, which the note on code that moved names. The
    prompt prints the note's line for `m4` and no text of `m4`. The one cached response
    lists the note's key, the four kept keys and `m4`, and the answer is served and
    stored as no precedent. Fails when the row lists no key of a memory the note names,
    or when a precedent is stored over a window that holds no hit of that memory."""
    _five_ranked(prec_env, far_below=True)
    degradations.begin()
    out = await _ask(window_rel_floor=0.75)
    await settle()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    assert degradations.current() == [], "no read of the ask fell back"
    [(_system, user)] = prec_env.llm.calls
    assert _NOTE_LINE in user and _TEXT["m4"] not in user
    [row] = cache.rows.values()
    assert (row["stage"], row["text"]) == ("ask_synthesize", ANSWER)
    assert row["window_keys"] == ["code:staleness", "m1", "m2", "m3", "m5", "m4"]
    assert prec_env.inserts == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("code_bound", "no_rows_beside_the_search")
async def test_a_precedent_is_stored_when_the_window_holds_each_memory_the_note_names(
    prec_env: Any, cache: _Cache
) -> None:
    """The same five memories with no cut: the window holds `m4`, the memory the note on
    code that moved names. The cached response lists the note's key and the five memory
    keys, the answer is stored as a precedent whose row lists the same six, and a second
    ask is served from it with no model call. Fails when the note keeps its window out
    of the precedents or its call out of the cache."""
    _five_ranked(prec_env, far_below=False)
    out = await _ask()
    await settle()
    assert (out.source, out.memory_keys) == ("synthesized", ["m1"])
    [(_system, user)] = prec_env.llm.calls
    assert _NOTE_LINE in user and _TEXT["m4"] in user
    listed = ["code:staleness", *_TEXT]
    [row] = cache.rows.values()
    assert sorted(row["window_keys"]) == listed
    [stored] = prec_env.inserts
    assert sorted(stored["window_keys"]) == listed
    again = await _ask()
    assert again.source == "precedent" and len(prec_env.llm.calls) == 1
