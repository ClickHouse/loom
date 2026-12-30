"""A cached model response of `memory.ask` lists the memory keys its prompt was written
from (`window_keys`), and a user erasure and `memory.redact` delete it by those keys. A
hit that prints the text of memory rows under another key lists their keys beside its
own, as its leg read them: a chunk hit names the memory its passage was cut from
(`parent_memory_key`), a current-state observation keeps the key of the memory row it
repeats and a session digest the keys of the memories it compressed. The ask publishes
one list once its window is settled, the keys of the pool and of every ranked row outside
it, and each model call that follows stores it: a synthesis, whose prompt stands for the
ranked rows it leaves out with one line, the deep pass's selector, whose prompt prints
every candidate, and the consistency judge."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_search import _MemorySearchHit
from server.memory.app import deep_evidence
from server.memory.app.ask import synthesis
from server.memory.app.retrieval import (
    SearchQuery,
    fetch_current_state_observation,
    fetch_entity_summaries,
    fetch_session_summaries,
)
from server.memory.app.retrieval.chunks import _chunk_primary_hit
from server.memory.app.retrieval.side_legs import _record_hits
from server.memory.app.search.assemble import _summary_hit_to_wire
from server.memory.app.search.evidence import _derived_evidence_hit, _temporal_diff_evidence_hit
from server.memory.app.search.vector_legs import _wire_hit
from server.memory.store import redaction
from server.memory.store.rows import identity_key
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.model_cache_fake import settle
from tests.unit.test_ask_raw_turn_cache import VERDICT, _no_source_turns, _replies
from tests.unit.test_ask_raw_turn_cache import cache as cache  # the fixture
from tests.unit.test_current_state_observation import StubCH
from tests.unit.test_memory_ask import _hit
from tests.unit.test_memory_ask_precedents import _ask
from tests.unit.test_memory_ask_precedents import prec_env as prec_env  # the fixture
from tests.unit.test_memory_verify import _row
from tests.unit.test_profile_redaction import _StatefulLocalCH
from tests.unit.test_rolling_ask_cache import _Cache

needs_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

ANSWER = "Your favorite color is blue [m1]."
_INSERT_ROW = (
    "INSERT INTO loom.llm_response_cache (model, key, org, text, window_keys) VALUES "
    "({model:String}, {key:String}, {org:String}, {text:String}, {keys:Array(String)})"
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
    return [_hit("m1", excerpt="favorite color: blue"), _hit("m2", excerpt="lives in Oslo")]


# The keys the one cache row of an ask of each kind lists.
_LISTED = {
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
    the memory's row and its observation lists the key once; a window of memory rows
    lists their keys alone. Fails when a hit that prints a memory's text is listed under
    its own key only: a delete by the memory's key then finds no row written from that
    text."""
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
    [("observation", "user_city"), ("chunk", "user_bio"), ("digest", "user_job")],
)
async def test_a_delete_by_the_memorys_key_finds_the_row_written_from_its_hit(
    prec_env: Any, cache: _Cache, kind: str, memory_key: str
) -> None:
    """The row an ask stored from an observation or a chunk of a memory, or from a
    digest that compressed it, put in the cache table as stored, is found by
    `memory.redact`'s own delete for the memory's key and by no delete for another key.
    Fails when the delete's predicate matches no key of the row."""
    prec_env.hits = await _window(kind)
    await _ask(precedents=False)
    await settle()
    [row] = cache.rows.values()
    table = _StatefulLocalCH(clickhouse_local.ddl("llm_response_cache"))
    await table.execute(
        _INSERT_ROW,
        {
            "model": row["model"],
            "key": row["key"],
            "org": row["org"],
            "text": row["text"],
            "keys": row["window_keys"],
        },
    )
    assert await redaction.delete_llm_response_cache_by_key("o", "user_name", ch=table) == 0
    assert await redaction.delete_llm_response_cache_by_key("o", memory_key, ch=table) == 1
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
    written from the memory's text. The hit's `derived_from`, which a search serves, stays
    empty."""
    stored = "user_city "
    hit = await _observation(stored, "Oslo")
    assert (hit.memory_key, hit.derived_from) == ("observation:user_city", [])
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
    from server.llm.cache import current_window_keys, set_window_keys

    set_window_keys(["earlier"])
    prec_env.hits = []
    out = await _ask(precedents=False)
    assert out.source != "synthesized" and prec_env.llm.calls == []
    assert current_window_keys() == ()


@pytest.mark.asyncio
async def test_a_synthesis_of_memory_rows_with_no_published_keys_stays_outside_the_cache(
    prec_env: Any, cache: _Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A synthesis prints the window's rows. When its ask has published no keys, a row
    stored for the response would list none, and a delete by a memory's key would not
    find it: the call runs outside the cache, and the answer is served. Fails when the
    response is stored under no key."""
    from server.memory.app.ask import pool

    monkeypatch.setattr(pool, "_publish_window_keys", lambda *rows: None)
    out = await _ask(precedents=False)
    await settle()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 1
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


@pytest.mark.asyncio
async def test_a_hit_that_carries_no_key_of_a_quoted_row_is_listed_under_its_own_key() -> None:
    """An entity summary, a computed row, a typed record with no parent memory and a
    passage of a session whose extraction served no memory carry no key of a memory row
    on the hit, and a typed record with a parent is keyed by it; a passage whose
    extraction served a memory names it. Fails when a key is made up for one of them."""
    entity = {"entity": "oslo", "content_excerpt": "Oslo: the user's city.", "distance": 0.2}
    (summary,) = await fetch_entity_summaries(
        StubCH(returns=[entity]),
        org="o",
        namespace="ns",
        agent="*",
        user_id="u",
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["oslo"],
    )
    span = {"interval_days": 7, "from_date": "2026-01-01", "to_date": "2026-01-08"}
    hits = [
        _summary_hit_to_wire("ns", summary),
        _derived_evidence_hit({"op": "count", "count": 3}, [], namespace="ns"),
        _temporal_diff_evidence_hit(span, [], namespace="ns"),
        _record(""),
        _record("ticket/7"),
        _session_passage(""),
    ]
    own = [
        "entity_summary:oslo",
        "derived_aggregate",
        "temporal_diff",
        "record:ticket:00000000-0000-4000-8000-000000000007",
        "ticket/7",
        "chunk:s2:0",
    ]
    assert [hit.memory_key for hit in hits] == own
    assert synthesis._rendered_keys(hits) == own
    served_first = _session_passage("door_note")
    assert synthesis._rendered_keys([served_first]) == ["chunk:s2:0", "door_note"]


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
