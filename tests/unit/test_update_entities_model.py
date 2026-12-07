"""`entities` on `memory.update` and `memory.update_by_id`: the field's shape, the
list a revision stores and pairs, and the SDK helpers that send it."""

from __future__ import annotations

from typing import Any

import pytest
from loom import Agent

from server.memory.api.models_crud import (
    MemorySetInput,
    MemoryUpdateByIdInput,
    MemoryUpdateInput,
)
from server.memory.app import edge_links, projections
from server.memory.app.set_entities import (
    declared_entities,
    revision_entities,
    stored_entities,
)
from server.memory.domain import triples_follow_rows as tfr
from server.memory.domain.entity_sentinels import NONE_SENTINEL

_BY_ID = {"org": "o", "memory_id": "m"}
_BY_KEY = {"org": "o", "namespace": "n", "memory_key": "k"}


@pytest.mark.parametrize(
    ("model", "address"), [(MemoryUpdateByIdInput, _BY_ID), (MemoryUpdateInput, _BY_KEY)]
)
def test_a_revision_tells_no_entities_from_an_empty_list(model: Any, address: dict) -> None:
    """A field defaulting to `[]` could not say "the value names none": every revision
    that sends nothing would clear the row's entities."""
    assert model(**address).entities is None
    assert model(**address, entities=[]).entities == []
    assert model(**address, entities=["Orion", "Vega"]).entities == ["Orion", "Vega"]


@pytest.mark.parametrize("model", [MemoryUpdateByIdInput, MemoryUpdateInput])
def test_the_field_takes_the_list_memory_set_takes(model: Any) -> None:
    """The array a revision accepts is the one `memory.set` accepts, limits included;
    only "not sent" is added."""
    wanted = MemorySetInput.model_json_schema()["properties"]["entities"]
    got = model.model_json_schema()["properties"]["entities"]
    array = {k: v for k, v in wanted.items() if k not in ("default", "title", "description")}
    assert got["default"] is None
    assert got["anyOf"] == [array, {"type": "null"}]


def test_sent_entities_are_stored_in_the_form_memory_set_stores() -> None:
    """A second canonical form would store "The Billing Services" under a name no
    `entity_filter` and no row written by `memory.set` uses."""
    from server.memory.domain.graph_quality import canonical_entities

    sent = ["The Billing Services", "billing service", "Ledger DB", ""]
    assert revision_entities(sent, ["orion"], "any text") == canonical_entities(sent)
    assert revision_entities(sent, ["orion"], "any text") == ["billing service", "ledger db"]


def test_an_empty_list_is_stored_whatever_the_row_held() -> None:
    assert revision_entities([], ["orion", "vega"], "Orion ships with Vega") == []
    assert revision_entities([], ["orion", "vega"], None) == []


def test_a_revision_that_sends_none_keeps_the_entities_its_text_still_names() -> None:
    """Copying the replaced value's list keeps `lyra` on a row that no longer names it."""
    stored = ["orion", "vega", "lyra"]
    assert revision_entities(None, stored, "Orion ships with Vega") == ["orion", "vega"]
    # A structured value is read by its text, as a carried relation's is.
    assert revision_entities(None, stored, {"ship": "Orion", "port": "Lyra"}) == ["orion", "lyra"]
    assert revision_entities(None, stored, "Nothing sails today") == []


def test_the_name_test_is_the_carried_relations() -> None:
    """A stored name is the canonical one (`billing service` for "Billing Services"),
    so an exact word match would drop every plural the text spells out."""
    stored = ["billing service", "ledger"]
    text = "The Billing Services team moved the ledgers"
    assert tfr.named_in(text, stored) == stored
    assert tfr.named_in(text, stored) == [e for e in stored if tfr.entity_in(text, e)]
    assert tfr.named_in("The service bills monthly", stored) == []


def test_the_first_person_is_kept_as_a_carried_relations_subject_is() -> None:
    """A first-person value never spells `user`, the form "I" is stored in: a test of the
    words alone drops it at every revision, and the row's pair with it."""
    from server.memory.domain.graph_quality import canonical_entities

    stored = canonical_entities(["I", "Berlin"])
    assert stored == ["user", "berlin"]
    assert revision_entities(None, stored, "I moved to Berlin last year") == stored
    # The lead-in is not part of the text matched, so "User" there names nobody.
    assert revision_entities(None, stored, "User stated that I live in Berlin") == stored
    assert revision_entities(None, stored, "I moved to Lisbon") == ["user"]


def test_a_high_row_keeps_its_list_whatever_its_text_names() -> None:
    """A 'high' row's text is never read for the graph, and seldom spells the entities
    its writer declared: the name test would drop them, and the row's edges with them."""
    stored = ["billing", "stripe"]
    assert revision_entities(None, stored, "Rotate the vault key daily", high=True) == stored
    assert revision_entities(None, stored, "Rotate the vault key daily") == []
    assert revision_entities(["Vault"], stored, "Rotate the vault key daily", high=True) == [
        "vault"
    ]
    assert revision_entities(None, [], "Rotate the vault key daily", high=True) is None


def test_a_list_declared_empty_is_stored_with_the_workers_mark() -> None:
    """An empty array is what the entity worker scans for: it would tag a row whose
    writer said the value names none. A list no name is left of was not declared."""
    assert stored_entities([], declared=True) == [NONE_SENTINEL]
    assert stored_entities(["orion"], declared=True) == ["orion"]
    assert stored_entities([], declared=False) == []
    # A row holding only the mark stores no entity: its column is carried, mark included.
    assert revision_entities(None, [NONE_SENTINEL], "Orion ships with Vega") is None


def test_a_row_that_stores_no_entity_or_keeps_its_value_carries_its_column() -> None:
    """None is "mine a changed value and copy the column": an empty list instead would
    stop the mining of every row written without entities."""
    assert revision_entities(None, [], "Orion ships with Vega") is None
    # The extraction worker's sentinel is not an entity of the row.
    assert revision_entities(None, [NONE_SENTINEL], "Orion ships with Vega") is None
    # An unchanged value: its text need not spell an entity its writer declared.
    assert revision_entities(None, ["orion", "ceres"], None) is None


def _row() -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": "bot",
        "user_id": "u1",
        "session_id": "s1",
        "memory_key": "k",
        "memory_id": "00000000-0000-0000-0000-0000000000a1",
        "version": 7,
        "confidence": 1.0,
        "status": "active",
        "sensitivity": "",
        "tags": [],
        "source_trace": "",
    }


@pytest.fixture
def fenced() -> list[dict[str, Any]]:
    """The keyword arguments of each `end_overtaken_edges` call."""
    return []


@pytest.fixture
def projected(monkeypatch: pytest.MonkeyPatch, fenced: list[dict[str, Any]]) -> list[list[str]]:
    """The entity lists `project_revised_edges` hands to the edge writer."""
    seen: list[list[str]] = []

    async def write(input: Any, results: Any, **_: Any) -> None:
        seen.append(list(input.entries[0].entities))

    async def none_overtaken(*_: Any, **kw: Any) -> None:
        fenced.append(kw)

    monkeypatch.setattr(projections, "write_entity_edges", write)
    monkeypatch.setattr(edge_links, "end_overtaken_edges", none_overtaken)
    return seen


async def test_a_revisions_entities_are_paired_and_its_text_is_not_mined(
    projected: list[list[str]],
) -> None:
    """Mining beside the list links `panama` and `canal`, which the writer did not name."""
    value = "Orion ships with Vega through the Panama canal"
    await edge_links.project_revised_edges(
        _row(), value, op="memory.update", ch=None, entities=["Orion", "Vega"], declared=True
    )
    assert projected == [declared_entities(["Orion", "Vega"])] == [["orion", "vega"]]


async def test_a_revision_that_sent_none_pairs_the_kept_entities_and_the_mined_names(
    projected: list[list[str]],
) -> None:
    """The kept list may be the entity worker's tags: pairing it alone leaves a name only
    the new text carries out of the graph."""
    await edge_links.project_revised_edges(
        _row(), "Alice moved to Lisbon", op="memory.update", ch=None, entities=["alice"]
    )
    (ents,) = projected
    assert ents[0] == "alice"
    assert "lisbon" in ents
    assert len(ents) == len(set(ents))


async def test_a_high_row_projects_the_list_it_has_and_is_never_mined(
    projected: list[list[str]], fenced: list[dict[str, Any]]
) -> None:
    """`memory.set` links a 'high' row's declared pairs; its text stays out of the graph."""
    row = {**_row(), "sensitivity": "high"}
    value = "Orion ships with Vega through the Panama canal"
    await edge_links.project_revised_edges(row, value, op="memory.update", ch=None)
    assert projected == []
    await edge_links.project_revised_edges(
        row, value, op="memory.update", ch=None, entities=["orion", "vega"]
    )
    assert projected == [["orion", "vega"]]
    # The fence reads a 'high' row as holding the edges of the entities on it.
    assert fenced[-1]["entities"] == ["orion", "vega"]
    assert len(fenced[-1]["high"]) == 1


@pytest.mark.parametrize("entities", [[], ["Orion"]])
async def test_fewer_than_two_entities_make_no_pair_and_no_mining(
    projected: list[list[str]], entities: list[str]
) -> None:
    """A list read as "not sent" when it is short would mine the value instead."""
    await edge_links.project_revised_edges(
        _row(),
        "Orion ships with Vega",
        op="memory.update",
        ch=None,
        entities=entities,
        declared=True,
    )
    assert projected == []


async def test_a_revision_with_no_list_is_mined(projected: list[list[str]]) -> None:
    await edge_links.project_revised_edges(
        _row(), "Orion ships with Vega", op="memory.update", ch=None
    )
    assert len(projected) == 1
    assert {"orion", "vega"} <= set(projected[0])


class _CaptureTransport:
    def __init__(self) -> None:
        self.payload: dict[str, Any] = {}

    async def post(self, op_path, payload, idempotency_key=None, *, timeout_s=None):
        self.payload = payload
        return {"updated": True}

    async def close(self) -> None:
        return None


@pytest.fixture
def agent() -> Agent:
    agent = Agent(org="o", namespace="n", agent="ag", api_key="x")
    agent.transport = _CaptureTransport()
    return agent


async def test_the_sdk_sends_entities_only_when_set(agent: Agent) -> None:
    """A helper that always sends the field tells a server "names none" on every
    revision; one that drops an empty list cannot say it at all."""
    await agent.memory.update("k", "v")
    assert "entities" not in agent.transport.payload
    await agent.memory.update_by_id("m", "v")
    assert "entities" not in agent.transport.payload

    await agent.memory.update("k", "v", entities=["Orion", "Vega"])
    assert agent.transport.payload["entities"] == ["Orion", "Vega"]
    await agent.memory.update_by_id("m", "v", entities=[])
    assert agent.transport.payload["entities"] == []
