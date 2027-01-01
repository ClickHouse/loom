"""Chain questions follow the first hop's answer entity into a
second retrieval; value-suffixed keys collapse onto the attribute's key."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app.ask.completion import bridge_entities
from server.memory.app.ask.prompts import _CHAIN_NOTE
from server.memory.app.ask.question_shapes import is_chain_question
from server.memory.app.extract import ExtractedFact
from server.memory.app.extract.keys import strip_value_suffix, strip_value_suffixes


def test_chain_questions_are_detected_and_single_hops_are_not() -> None:
    for q in (
        "Which country does the current CEO of Northwind hold citizenship of?",
        "What is the country of citizenship of the spouse of the author of Our Mutual Friend?",
        "In which location did the spouse of Oren of Vask pass away?",
        "What is the capital city of the country where the sport associated with Finn Hale has its origin?",
        "Which faith is the partner of Nora Pike associated with?",
        "On which continent was the place of birth of Eli Marsh located?",
    ):
        assert is_chain_question(q), q
    for q in (
        "Who is the CEO of Northwind?",
        "What is Melanie's dog's name?",
        "When did Melanie run a charity race?",
        "Where has Melanie camped?",
        "How old is Xu Jia?",
    ):
        assert not is_chain_question(q), q
    assert "CHAINS two facts" in _CHAIN_NOTE and "memory wins" in _CHAIN_NOTE


def test_bridge_entities_are_the_hits_entities_the_question_does_not_name() -> None:
    q = "Which country does the current CEO of Northwind hold citizenship of?"
    hits = [
        SimpleNamespace(memory_key="northwind_ceo", entities=["northwind", "otto vance"]),
        SimpleNamespace(memory_key="northwind_hq", entities=["Northwind", "San Francisco"]),
        SimpleNamespace(memory_key="x", entities=["user", "the"]),
        SimpleNamespace(memory_key="y", entities=["Lena Frost"]),
    ]
    assert bridge_entities(hits, q) == ["otto vance", "San Francisco"]
    assert bridge_entities(hits, q, limit=3) == ["otto vance", "San Francisco", "Lena Frost"]
    assert bridge_entities([], q) == []
    # An entity the question already names is not a bridge.
    assert bridge_entities([SimpleNamespace(entities=["northwind", "ceo"])], q) == []
    # The wire hit model carries text, not entities: names come from the excerpt.
    wire = [
        SimpleNamespace(
            memory_key="northwind_ceo",
            content_excerpt='"The current CEO of Northwind is Otto Vance." (#northwind_ceo)',
        ),
        SimpleNamespace(memory_key="k2", content_excerpt="User asked about Northwind on Monday."),
        SimpleNamespace(
            memory_key="k3",
            content_excerpt="Eli Marsh was born in the city of Bengaluru. [eli_marsh_birthplace]",
        ),
    ]
    assert bridge_entities(wire, q, limit=4) == ["Otto Vance", "Eli Marsh", "Bengaluru"]


def test_value_suffix_strip_only_drops_proper_nouns_the_value_states() -> None:
    assert (
        strip_value_suffix(
            "eli_marsh_birthplace_bengaluru", "Eli Marsh was born in the city of Bengaluru."
        )
        == "eli_marsh_birthplace"
    )
    # An attribute word that appears lower-case in the value stays.
    assert (
        strip_value_suffix(
            "ada_quill_association_sport",
            "Ada Quill is associated with the sport of association football.",
        )
        == "ada_quill_association_sport"
    )
    # Never below three parts; never a token the value does not capitalise.
    assert strip_value_suffix("user_city_paris", "User lives in Paris.") == "user_city_paris"
    assert (
        strip_value_suffix("fabrikam_ceo_rex_holt", "The CEO of Fabrikam Inc. is Rex Holt.")
        == "fabrikam_ceo"
    )
    assert strip_value_suffix("fabrikam_ceo", "Rex Holt") == "fabrikam_ceo"
    facts = [
        ExtractedFact(
            "eli_marsh_birthplace_bengaluru", "Eli Marsh was born in the city of Bengaluru."
        )
    ]
    assert strip_value_suffixes(facts)[0].memory_key == "eli_marsh_birthplace"


def test_bridge_rows_are_read_by_the_subjects_key_slug() -> None:
    import inspect

    from server.memory.app import ask as ma
    from server.memory.app.ask import completion, pool

    assert completion.key_slug("Inés Ruíz") == "in_s_ru_z"
    assert completion.key_slug("The University of the Arts") == "university_of_the_arts"
    assert completion.key_slug("Otto Vance") == "otto_vance"
    assert completion.key_slug("UK") == "uk"
    # The entity follow is the ask's question-shaped widening phase.
    from server.memory.app.ask import pipeline

    assert "_fill_pool(" in inspect.getsource(ma.ask)
    assert "_widen_by_question(" in inspect.getsource(pipeline._fill_pool)
    src = inspect.getsource(pool._widen_by_question)
    assert "bridge_rows_by_key(search_input, _bridge" in src
    assert 'f"{_bridge}: {question}"' in src  # the semantic follow remains the fallback


def test_bridges_come_from_fact_rows_before_chunks() -> None:
    from types import SimpleNamespace

    from server.memory.app.ask.completion import bridge_entities

    q = "Which country does the current CEO of Northwind hold citizenship of?"
    hits = [
        SimpleNamespace(
            source="chunk",
            content_excerpt="12. The CEO of Northwind is Cal Reed. 13. Paris is lovely.",
            entities=[],
        ),
        SimpleNamespace(
            source="fact",
            content_excerpt="The chief executive officer of Northwind is Otto Vance.",
            entities=[],
        ),
    ]
    assert bridge_entities(hits, q, limit=2)[0] == "Otto Vance"


@pytest.mark.asyncio
async def test_a_bridge_row_the_pool_holds_is_not_added_twice(monkeypatch) -> None:
    # each session's row of a key names its row, and one key cannot fill the read
    from server.memory.app.ask import completion
    from server.memory.app.ask.retrieval_legs import PooledRows
    from server.settings import settings

    asked: dict[str, Any] = {}

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            assert "LIMIT {per_key:UInt32} BY memory_key" in sql
            asked.update(params)
            return [
                {"agent": "a", "user_id": "u", "session_id": s, "memory_key": "k", "value": "v"}
                for s in ("s1", "s2")
            ]

    monkeypatch.setattr(settings, "memory_search_per_key_cap", 3)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    inp = SimpleNamespace(
        org="o",
        namespace="n",
        scope="private",
        agent="a",
        user_id="u",
        session_id=None,
        session_ids=[],
        run_id=None,
    )
    hits = await completion.bridge_rows_by_key(inp, "Otto Vance")
    assert (asked["per_key"], asked["lim"]) == (3, 6)
    pooled_hit = SimpleNamespace(memory_key="k", session_id="s1")
    pooled_hit._row_identity = ("a", "u", "s1")
    pooled = PooledRows([pooled_hit], "n")
    assert [h.session_id for h in hits if pooled.add(h)] == ["s2"]


@pytest.mark.asyncio
async def test_the_belt_judges_each_bridge_row_by_its_stamped_tags(monkeypatch) -> None:
    # two sessions' rows of one bridge key, one tagged; the bridge input has no tags, so both
    # rows reach the belt, which judges each by its own tags and reads none by key
    from server.memory.app import search_tag_filter as belt
    from server.memory.app.ask import completion

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return [
                {
                    "agent": "a",
                    "user_id": "u",
                    "session_id": "s1",
                    "memory_key": "k",
                    "value": "France",
                    "tags": ["project:x"],
                },
                {
                    "agent": "a",
                    "user_id": "u",
                    "session_id": "s2",
                    "memory_key": "k",
                    "value": "Belgium",
                    "tags": [],
                },
            ]

    async def _no_key_read(*a: Any, **k: Any) -> dict[Any, Any]:
        raise AssertionError("each bridge row carries its own tags")

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(belt, "read_row_tags", _no_key_read)
    inp = SimpleNamespace(
        org="o",
        namespace="n",
        scope="private",
        agent="a",
        user_id="u",
        session_id=None,
        session_ids=[],
        run_id=None,
    )
    hits = await completion.bridge_rows_by_key(inp, "Otto Vance")
    req = SimpleNamespace(org="o", namespace="n", tags=["project:x"], tags_soft=False)
    work: dict[str, Any] = {}
    kept = await belt.enforce_hard_tag_filter(hits, req, work, ["n"])
    assert [h.content_excerpt for h in kept] == ["France"] and work == {"tag_filter_dropped": 1}
