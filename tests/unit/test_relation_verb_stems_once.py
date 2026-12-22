"""Extraction keeps a relation verb as the model wrote it, and the triple writer stems it
once, as it stems a point write's: a stem stemmed again can change ("founded by" ->
"found_by" -> "find_by"), so an extracted fact and a `memory.set` of the same fact store
one relation."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.llm.client import LLMResult
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
from server.memory.api.models_crud import MemorySetInput
from server.memory.app.extract.keys import relation_canonical_key
from server.memory.app.extract.models import ExtractedFact
from server.memory.app.extract.parse import _parse_fact_list
from server.memory.app.extract.relations import _backfill_relations
from server.memory.app.projections import write_entity_triples
from server.memory.domain.graph_quality import declared_cardinality

# The write's arrival, passed in: the stored rows depend on no clock.
_ARRIVED = datetime(2026, 3, 1, 12)


class _StubCH:
    """Keeps the inserts; reads nothing, so the repair closes nothing."""

    def __init__(self) -> None:
        self.inserts: dict[str, list[dict[str, Any]]] = {}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        self.inserts.setdefault(table, []).extend(rows)


def _extracted(*triples: tuple[str, str, str]) -> list[list[tuple[str, str, str]]]:
    """Each triple as the extractor's reply states it, one fact each, as parsed."""
    facts = [
        {"key": f"k{i}", "value": "v", "relations": [{"s": s, "v": v, "o": o}]}
        for i, (s, v, o) in enumerate(triples)
    ]
    return [f.relations for f in _parse_fact_list(json.dumps({"facts": facts}))]


def _stated(*triples: tuple[str, str, str]) -> list[list[tuple[str, str, str]]]:
    """Each triple as a point write states it, once its input is validated."""
    return [
        MemorySetInput(
            org="o", namespace="ns", agent="a", memory_key="k", value="v", relations=[t]
        ).relations
        for t in triples
    ]


async def _stored(
    relations: list[list[tuple[str, str, str]]], valid_at: list[datetime | None]
) -> list[dict[str, Any]]:
    """The `loom.entity_triples` rows one write of these entries inserts."""
    write = MemoryBulkSetInput(
        org="o",
        namespace="ns",
        agent="a",
        entries=[
            _BulkSetEntry(memory_key=f"k{i}", value="v", relations=rels, valid_at=at)
            for i, (rels, at) in enumerate(zip(relations, valid_at, strict=True))
        ],
    )
    results = [_BulkSetResult(memory_key=e.memory_key, version=0) for e in write.entries]
    ch = _StubCH()
    await write_entity_triples(write, results, ch=ch, arrived_at=_ARRIVED)
    return ch.inserts["loom.entity_triples"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extracted", "stated", "relation"),
    [
        ("founded by", "founded_by", "found_by"),
        ("releases", "releases", "releas"),
        ("supersedes", "supersedes", "supersed"),
    ],
)
async def test_an_extracted_verb_is_stored_as_a_point_writes(
    extracted: str, stated: str, relation: str
) -> None:
    from_extraction = await _stored(_extracted(("acme", extracted, "ann")), [None])
    from_point_write = await _stored(_stated(("acme", stated, "ann")), [None])
    assert [t["relation"] for t in from_extraction] == [relation]
    assert from_extraction == from_point_write


@pytest.mark.asyncio
async def test_an_extracted_ended_verb_moves_before_a_dated_value_as_a_point_writes() -> None:
    # "lived in" states an ended state only as written: its stem reads "live_in".
    triples = (("user", "lived in", "london"), ("user", "lives in", "paris"))
    moved_in = _ARRIVED - timedelta(days=30)
    from_extraction = await _stored(_extracted(*triples), [None, moved_in])
    from_point_write = await _stored(_stated(*triples), [None, moved_in])
    london, paris = from_extraction
    assert london["relation"] == paris["relation"] == "live_in"
    assert london["seen_at"] < paris["valid_from"] == moved_in
    assert from_extraction == from_point_write


def test_parse_keeps_the_verb_as_written_and_drops_one_that_stores_as_nothing() -> None:
    (relations,) = _extracted(("Acme", " Founded \n By ", "Ann"))
    assert relations == [("acme", "Founded By", "ann")]
    for verb in ("is", "has", "!!", "x"):
        assert _extracted(("acme", verb, "ann")) == [[]], verb


def test_a_fact_without_a_relation_list_keeps_its_derived_operands() -> None:
    reply = {
        "facts": [
            {
                "key": "k",
                "value": "User bought two lamps.",
                "relations": None,
                "derived": [{"predicate": "bought", "object": "lamp", "numeric_value": 2}],
            }
        ]
    }
    (fact,) = _parse_fact_list(json.dumps(reply))
    assert fact.relations == []
    assert [(d["predicate"], d["object"]) for d in fact.derived] == [("buy", "lamp")]


class _BackfillClient:
    def __init__(self, relations: list[dict[str, Any]]) -> None:
        self.text = json.dumps({"relations": relations})

    async def complete(self, **_: Any) -> LLMResult:
        return LLMResult(text=self.text, tokens_in=1, tokens_out=1, provider="t", model="t")


@pytest.mark.asyncio
async def test_the_backfill_keeps_verbs_as_written_and_one_triple_per_stored_verb() -> None:
    client = _BackfillClient(
        [
            {"i": 0, "s": "acme", "v": "founded  by", "o": "ann"},
            {"i": 0, "s": "acme", "v": "founded_by", "o": "ann"},  # stored as the one above
            {"i": 0, "s": "acme", "v": "is", "o": "company"},  # a copula stores as nothing
            {"i": 0, "s": "acme", "v": "employs", "o": "bob"},
        ]
    )
    facts = [ExtractedFact("k", "Acme was founded by Ann.", entities=["acme", "ann"])]
    out, _, gained = await _backfill_relations(facts, client=client)
    assert gained == 1
    assert out[0].relations == [("acme", "founded by", "ann"), ("acme", "employs", "bob")]


@pytest.mark.asyncio
async def test_a_declared_single_valued_verb_keys_extracted_and_backfilled_facts_alike() -> None:
    declared = declared_cardinality([("founded_by", "one")])
    reply = {
        "facts": [
            {
                "key": "acme_founder",
                "value": "Acme was founded by Ann.",
                "entities": ["acme", "ann"],
                "relations": [{"s": "acme", "v": "founded by", "o": "ann"}],
            }
        ]
    }
    (first_pass,) = _parse_fact_list(json.dumps(reply))
    client = _BackfillClient([{"i": 0, "s": "acme", "v": "founded by", "o": "ann"}])
    facts = [ExtractedFact("k", "Acme was founded by Ann.", entities=["acme", "ann"])]
    (backfilled,), _, _ = await _backfill_relations(facts, client=client)
    # Both spell the verb as written, not its stem (`acme_found_by`).
    assert relation_canonical_key(first_pass, declared) == "acme_founded_by"
    assert relation_canonical_key(backfilled, declared) == "acme_founded_by"
