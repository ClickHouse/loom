"""A cached model response of `memory.ask` lists the memory keys its prompt was written
from (`window_keys`), and a user erasure and `memory.redact` delete it by those keys. A
hit that prints the text of a memory row under another key lists that row's key beside its
own: a chunk hit names the memory its passage was cut from (`parent_memory_key`), and a
current-state observation is keyed `observation:<memory_key>` after the memory it repeats.
A synthesis row also lists the ranked rows its prompt leaves out of the window, which its
elision note counts, dates and names by key, and the row of the deep pass's selector lists
every candidate its prompt prints. The consistency judge's row lists the keys the ask
publishes for its window."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.api.models_search import _MemorySearchHit
from server.memory.app import deep_evidence
from server.memory.app.ask import synthesis
from server.memory.app.retrieval import fetch_current_state_observation
from server.memory.app.search.assemble import _summary_hit_to_wire
from server.memory.store import redaction
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.model_cache_fake import settle
from tests.unit.test_ask_raw_turn_cache import VERDICT, _no_source_turns, _replies
from tests.unit.test_ask_raw_turn_cache import cache as cache  # the fixture
from tests.unit.test_current_state_observation import StubCH
from tests.unit.test_memory_ask import _hit
from tests.unit.test_memory_ask_precedents import _ask
from tests.unit.test_memory_ask_precedents import prec_env as prec_env  # the fixture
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
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["city"],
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
    if kind == "row_and_its_observation":
        return [_hit("user_city", excerpt="lives in Oslo"), await _observation("user_city", "Oslo")]
    return [_hit("m1", excerpt="favorite color: blue"), _hit("m2", excerpt="lives in Oslo")]


# The keys the one cache row of an ask of each kind lists.
_LISTED = {
    "observation": ["observation:user_city", "user_city"],
    "chunk": ["chunk:s1:3", "user_bio"],
    "row_and_its_observation": ["user_city", "observation:user_city"],
    "plain": ["m1", "m2"],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(_LISTED))
async def test_a_cache_row_lists_the_memory_keys_its_hits_quote(
    prec_env: Any, cache: _Cache, kind: str
) -> None:
    """A window that holds only an observation or a chunk of a memory stores a row that
    lists the memory's key and the hit's own; a window that holds the memory's row and
    its observation lists the key once; a window of memory rows lists their keys alone.
    Fails when a hit that prints a memory's text is listed under its own key only: a
    delete by the memory's key then finds no row written from that text."""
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
@pytest.mark.parametrize(
    ("kind", "memory_key"), [("observation", "user_city"), ("chunk", "user_bio")]
)
async def test_a_delete_by_the_memorys_key_finds_the_row_written_from_its_hit(
    prec_env: Any, cache: _Cache, kind: str, memory_key: str
) -> None:
    """The row an ask stored from an observation or a chunk of a memory, put in the cache
    table as stored, is found by `memory.redact`'s own delete for the memory's key and by
    no delete for another key. Fails when the delete's predicate matches no key of the
    row."""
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
    """The consistency judge sets no keys of its own: its verdict is stored under the
    keys the ask publishes for its window. Fails when that list holds an observation
    under its own key alone: a delete by the memory's key then finds no verdict on an
    answer written from the memory's text."""
    monkeypatch.setattr(settings, "memory_ask_consistency_check", True)
    prec_env.hits = await _window("observation")
    _replies(prec_env, "You live in Oslo [observation:user_city].", VERDICT)
    await _ask(consistency="inline", precedents=False)
    await settle()
    [row] = [r for r in cache.rows.values() if r["stage"] == "ask_consistency"]
    assert (row["text"], row["window_keys"]) == (VERDICT, _LISTED["observation"])


def test_a_hit_that_carries_no_key_of_a_quoted_row_is_listed_under_its_own_key() -> None:
    """A session digest, an entity summary, a computed row and a typed record with no
    parent memory carry no key of a memory row on the hit, and a typed record with a
    parent is keyed by it. Fails when a key is made up for one of them."""
    hits = [
        _MemorySearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt="text",
            distance=0.2,
            similarity=0.8,
            source=source,
        )
        for key, source in (
            ("summary:s1", "summary"),
            ("entity_summary:oslo", "entity_summary"),
            ("derived_aggregate", "derived"),
            ("temporal_diff", "computed"),
            ("record:ticket:7", "record"),
            ("ticket/7", "record"),
        )
    ]
    assert synthesis._rendered_keys(hits) == [hit.memory_key for hit in hits]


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
