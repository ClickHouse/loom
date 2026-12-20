"""namespace.register_ontology and namespace.list_ontology over the relation registry:
the relation fields wait for the fleet, keep their stored values when left out, pass the
registry's checks and limits, reach `load_relations` at once, and are audited before and
after; the list merges the seed under the namespace's entries."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context as auth_ctx
from server.auth import machines
from server.core.ch import sequential_reads_active
from server.core.errors import OverloadedError, ValidationError
from server.identity.api.models_namespace_catalog import (
    NamespaceListOntologyInput,
    NamespaceRegisterOntologyInput,
)
from server.identity.app import namespace_ontology as onto
from server.identity.domain import relations
from server.identity.store import ontology as store
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

_KEY = ("org", "namespace", "kind", "name")
T0 = datetime(2026, 5, 1, 12, 0, 0)


class Ontology:
    """loom.namespace_ontology over RecordingCH: each key answers its newest
    `updated_at`, the later insert on a tie, as FINAL does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ch = RecordingCH()
        self.ch.on("AND name = {name:String}", self._entry)
        self.ch.on("leftUTF8(description", self._snapshot)
        self.ch.on("FROM loom.namespace_ontology FINAL", self._entries)
        self.ch.install(monkeypatch, "server.identity.app.namespace_ontology")

    def final(self) -> list[dict[str, Any]]:
        newest: dict[tuple[Any, ...], dict[str, Any]] = {}
        for row in self.ch.inserted("namespace_ontology"):
            key = tuple(row[k] for k in _KEY)
            if key not in newest or row["updated_at"] >= newest[key]["updated_at"]:
                newest[key] = row
        return sorted(newest.values(), key=lambda r: (r["kind"], r["name"]))

    def _scoped(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            r for r in self.final() if (r["org"], r["namespace"]) == (params["org"], params["ns"])
        ]

    def _entry(self, _sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            r
            for r in self._scoped(params)
            if (r["kind"], r["name"]) == (params["kind"], params["name"])
        ]

    def _snapshot(self, _sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            r
            | {
                "description": r["description"][: params["chars"]]
                if r["kind"] == "entity_type"
                else ""
            }
            for r in self._scoped(params)
            if r["status"] == "accepted" or r["kind"] == "relation_verb"
        ]

    def _entries(self, _sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            r
            for r in self._scoped(params)
            if params.get("kind", r["kind"]) == r["kind"]
            and (r["kind"] == "relation_verb" or params.get("status", r["status"]) == r["status"])
        ]


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Ontology:
    onto._ontology_cache.clear()
    return Ontology(monkeypatch)


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The migrations the gate was asked about; every live replica runs this build."""
    asked: list[int] = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        asked.append(migration)
        return True

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return asked


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    now = [T0]
    monkeypatch.setattr(onto, "naive_utc_now_seconds", lambda: now[0])
    return now


@pytest.fixture(autouse=True)
def admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        auth_ctx, "current_auth", lambda: SimpleNamespace(subject="admin@example.com")
    )


def _register(**fields: Any) -> Any:
    body = {"org": "acme", "namespace": "eng", "kind": "relation_verb", **fields}
    return onto.handle_namespace_register_ontology(NamespaceRegisterOntologyInput(**body))


async def _list(**fields: Any) -> list[Any]:
    body = {"org": "acme", "namespace": "eng", **fields}
    return (await onto.handle_namespace_list_ontology(NamespaceListOntologyInput(**body))).entries


async def test_a_relation_field_on_another_kind_is_refused(
    table: Ontology, fleet: list[int]
) -> None:
    with pytest.raises(ValidationError) as refused:
        await _register(kind="entity_type", name="service", inverse="x")
    assert refused.value.extra["reason"] == "relation_fields_on_kind"
    assert table.ch.inserted("namespace_ontology") == [] and fleet == []


async def test_before_the_fleet_runs_the_registry_a_relation_field_waits(
    table: Ontology, clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind(_ch: Any, migration: int) -> bool:
        assert migration == relations.RELATION_REGISTRY_MIGRATION
        return False

    monkeypatch.setattr(machines, "fleet_at", behind)
    with pytest.raises(OverloadedError) as waiting:
        await _register(name="fixes", inverse="fixed_by")
    assert (waiting.value.status_code, waiting.value.message) == (503, machines.ROLLOUT_INCOMPLETE)
    assert waiting.value.extra["retry_after_s"] == 30
    assert waiting.value.extra["reason"] == "rollout_incomplete"
    assert table.ch.inserted("namespace_ontology") == []
    # A registration without relation fields is still served.
    out = await _register(kind="entity_type", name="service")
    assert out.registered and len(table.final()) == 1


async def test_a_registration_stores_every_relation_field(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    out = await _register(
        name="fixes",
        description="A change resolves an issue.",
        inverse="fixed_by",
        direction="item:change->item:issue",
        authority_class="strong",
        from_types=["item:change", "item:change"],
        to_types=["item:issue"],
        attributes=[{"name": "sev", "type": "enum", "enum": ["low", "high"], "required": True}],
        aliases=["closes"],
    )
    assert fleet == [relations.RELATION_REGISTRY_MIGRATION]
    [row] = table.ch.inserted("namespace_ontology")
    assert row == {
        "org": "acme",
        "namespace": "eng",
        "kind": "relation_verb",
        "name": "fixes",
        "status": "accepted",
        "description": "A change resolves an issue.",
        "cardinality": "",
        "created_by": "admin@example.com",
        "created_at": T0,
        "updated_at": T0,
        "inverse": "fixed_by",
        "direction": "item:change->item:issue",
        "authority_class": "strong",
        "from_types": ["item:change"],
        "to_types": ["item:issue"],
        "attributes": '[{"name":"sev","type":"enum","enum":["low","high"],"required":true}]',
        "aliases": ["closes"],
    }
    assert out.previous is not None and out.previous.origin == "seed"
    assert (out.previous.inverse, out.previous.created_by) == ("fixed_by", "")
    assert out.entry is not None
    assert out.entry.origin == "namespace" and out.entry.aliases == ["closes"]
    assert out.entry.attributes[0].model_dump() == {
        "name": "sev",
        "type": "enum",
        "enum": ["low", "high"],
        "required": True,
    }


async def test_fields_left_out_keep_their_stored_values(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(
        name="closes", inverse="closed_by", from_types=["item:change"], aliases=["shuts"]
    )
    clock[0] = T0 + timedelta(minutes=5)
    out = await _register(name="closes", description="now described")
    [row] = table.final()
    assert (row["inverse"], row["from_types"], row["aliases"]) == (
        "closed_by",
        ["item:change"],
        ["shuts"],
    )
    assert (row["description"], row["created_at"], row["updated_at"]) == (
        "now described",
        T0,
        T0 + timedelta(minutes=5),
    )
    assert out.previous is not None and out.previous.description == ""
    assert fleet == [relations.RELATION_REGISTRY_MIGRATION]  # the second call sent none


async def test_a_relation_field_on_a_seed_name_copies_the_seeds_other_fields(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="fixes", direction="item:change->item:issue")
    [row] = table.final()
    assert (row["inverse"], row["direction"], row["from_types"], row["to_types"]) == (
        "fixed_by",
        "item:change->item:issue",
        ["item"],
        ["item"],
    )
    # Without one, an entry of a seed name stays at the defaults and follows the seed.
    await _register(name="mentions", description="ours")
    [mentions] = [r for r in table.final() if r["name"] == "mentions"]
    assert (mentions["authority_class"], mentions["from_types"]) == ("", [])
    # Every field sent at its default follows the seed again.
    defaults = {"inverse": "", "direction": "", "authority_class": "", "from_types": []}
    defaults |= {"to_types": [], "attributes": [], "aliases": []}
    out = await _register(name="fixes", **defaults)
    assert table.final()[0]["direction"] == ""
    assert out.entry is not None and out.entry.inverse == "fixed_by"


async def test_a_second_change_in_the_same_second_still_wins(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="closes", inverse="closed_by")
    await _register(name="closes", inverse="shut_by")
    rows = table.ch.inserted("namespace_ontology")
    assert [r["updated_at"] for r in rows] == [T0, T0 + timedelta(seconds=1)]
    assert table.final()[0]["inverse"] == "shut_by"


async def test_a_bad_definition_is_refused_with_its_text(table: Ontology, fleet: list[int]) -> None:
    with pytest.raises(ValidationError) as refused:
        await _register(name="triggers", aliases=["sets_off", "causes"])
    assert (
        refused.value.message
        == "Not registered: causes is already a spelling of the relation caused_by."
    )
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "relation_alias_conflict",
        "aliases[1]",
    )
    with pytest.raises(ValidationError) as refused:
        await _register(name="closes", to_types=["item", "thing"])
    assert refused.value.message == (
        "Not registered: to_types[1] is not an endpoint type (item, item:<kind>, entity or "
        "entity:<kind>): thing."
    )
    # A repeated value stays in the list the checks read, so the path is the request's.
    with pytest.raises(ValidationError) as refused:
        await _register(name="closes", aliases=["shuts", "shuts", "Bad"])
    assert refused.value.extra["field"] == "aliases[2]"
    assert table.ch.inserted("namespace_ontology") == []


@pytest.mark.parametrize("status", ["accepted", "pending", "tombstoned"])
async def test_a_memory_verb_of_an_inverse_spelling_leaves_the_relation_editable(
    table: Ontology, fleet: list[int], clock: list[datetime], status: str
) -> None:
    await _register(name="fixed_by", status=status)
    ix = await onto.load_relations("acme", "eng")
    assert ix.spellings["fixed_by"] == ("fixes", True)
    out = await _register(name="fixes", inverse="fixed_by", direction="item:change->item:issue")
    assert out.registered
    ix = await onto.load_relations("acme", "eng")
    assert ix.spellings["fixed_by"] == ("fixes", True)
    assert ix.relations["fixes"].direction == ("item:change", "item:issue")


async def test_a_memory_verb_keeps_registering_without_relation_fields(
    table: Ontology, fleet: list[int]
) -> None:
    out = await _register(name="manag_by", cardinality="one")
    assert out.registered and out.previous is None and fleet == []
    assert table.final()[0]["attributes"] == "[]"


async def test_more_attributes_than_the_setting_are_refused(
    table: Ontology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_relation_attributes_max", 2)
    attributes = [{"name": f"a{i}", "type": "keyword"} for i in range(3)]
    with pytest.raises(ValidationError) as refused:
        await _register(name="closes", attributes=attributes)
    assert refused.value.extra["reason"] == "relation_attributes_max"
    assert refused.value.message == (
        "Not registered: 3 attributes is more than knowledge_relation_attributes_max (2)."
    )
    assert (await _register(name="closes", attributes=attributes[:2])).registered


async def test_a_relation_stored_past_a_lowered_attribute_limit_is_still_retired_and_accepted(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    attributes = [{"name": f"a{i}", "type": "keyword"} for i in range(3)]
    await _register(name="rates", inverse="rated_by", attributes=attributes)
    monkeypatch.setattr(settings, "knowledge_relation_attributes_max", 2)
    for status in ("tombstoned", "accepted"):
        clock[0] += timedelta(seconds=5)
        await _register(name="rates", status=status)
        [row] = table.final()
        assert (row["status"], len(json.loads(row["attributes"]))) == (status, 3)
    # An edit of another field keeps the stored attributes too.
    assert (await _register(name="rates", inverse="rated_in")).registered
    # Sending the attributes holds them to the limit.
    with pytest.raises(ValidationError) as refused:
        await _register(name="rates", attributes=attributes)
    assert refused.value.extra["reason"] == "relation_attributes_max"


async def test_a_new_relation_past_the_limit_is_refused_but_an_edit_or_retire_is_not(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_relations_max", 16)
    for i in range(15):
        await _register(name=f"verb_{i}")
    await _register(name="closes", inverse="closed_by")
    with pytest.raises(ValidationError) as refused:
        await _register(name="opens")
    assert refused.value.extra == {"reason": "relations_max", "count": 16, "limit": 16}
    assert refused.value.message.startswith("Not registered: the namespace holds 16 relations")
    clock[0] += timedelta(seconds=5)
    await _register(name="closes", description="edited")
    await _register(name="closes", status="tombstoned")
    assert (await _register(name="opens")).registered
    # Restoring the retired one would make 17 live.
    with pytest.raises(ValidationError):
        await _register(name="closes")


async def test_a_register_reaches_load_relations_at_once(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    before = await onto.load_relations("acme", "eng")
    assert "shuts" not in before.spellings and before.get("fixes") == relations.seed_entry("fixes")
    await _register(name="closes", aliases=["shuts"])
    after = await onto.load_relations("acme", "eng")
    assert after.spellings["shuts"] == ("closes", False)


async def test_a_snapshot_read_under_way_across_a_register_is_not_kept(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read answers its own caller, and the next read sees the registration."""
    read = store.read_snapshot
    held, release = asyncio.Event(), asyncio.Event()

    async def first_held(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        rows = await read(*args, **kwargs)
        if not held.is_set():
            held.set()
            await release.wait()
        return rows

    monkeypatch.setattr(store, "read_snapshot", first_held)
    reading = asyncio.create_task(onto.load_relation_cardinality("acme", "eng"))
    await held.wait()
    await _register(name="works_at", cardinality="one")
    release.set()
    assert await reading == {}
    assert await onto.load_relation_cardinality("acme", "eng") == {"work_at": "one"}


async def test_the_read_after_a_register_sees_an_insert_another_replica_holds(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ClickHouse replica the insert has not reached yet answers it only to a
    sequentially consistent read."""
    read = store.read_snapshot

    async def lagging(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        rows = await read(*args, **kwargs)
        return rows if sequential_reads_active() else []

    monkeypatch.setattr(store, "read_snapshot", lagging)
    await _register(name="works_at", cardinality="one")
    assert await onto.load_relation_cardinality("acme", "eng") == {"work_at": "one"}


def _stored(name: str, **fields: Any) -> dict[str, Any]:
    """A relation_verb row as a later build may have stored it."""
    return {
        "org": "acme",
        "namespace": "eng",
        "kind": "relation_verb",
        "name": name,
        "status": "accepted",
        "description": "",
        "cardinality": "",
        "created_by": "admin@example.com",
        "created_at": T0,
        "updated_at": T0,
        "inverse": "",
        "direction": "",
        "authority_class": "",
        "from_types": [],
        "to_types": [],
        "attributes": "[]",
        "aliases": [],
        **fields,
    }


async def test_an_entry_this_build_cannot_read_refuses_links_under_its_seed_spellings(
    table: Ontology,
) -> None:
    row = _stored("fixes", status="tombstoned", authority_class="absolute")
    await table.ch.insert("loom.namespace_ontology", [row])
    ix = await onto.load_relations("acme", "eng")
    for spelling in ("fixes", "fixed_by"):
        assert relations.normalise(ix, spelling, "item", "item", "a", "b") == relations.Refusal(
            "relation_unknown", "relation", spelling
        )


async def test_an_entry_this_build_cannot_read_is_replaced_only_with_all_seven_fields(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    colour = json.dumps([{"name": "sev", "type": "colour"}])
    await table.ch.insert("loom.namespace_ontology", [_stored("rates", attributes=colour)])
    six = {"inverse": "rated_by", "direction": "", "authority_class": "", "from_types": []}
    six |= {"to_types": [], "aliases": []}
    for fields in ({}, six):
        with pytest.raises(ValidationError) as refused:
            await _register(name="rates", status="tombstoned", **fields)
        assert refused.value.extra["reason"] == "relation_unreadable"
        assert refused.value.message == (
            "Not registered: the stored relation fields of rates are in a form this server "
            "cannot read; send all seven relation fields to replace them."
        )
    assert len(table.ch.inserted("namespace_ontology")) == 1
    attributes = [{"name": "sev", "type": "keyword"}]
    out = await _register(name="rates", status="tombstoned", attributes=attributes, **six)
    [row] = table.final()
    assert (row["status"], row["inverse"], row["attributes"]) == (
        "tombstoned",
        "rated_by",
        '[{"name":"sev","type":"keyword"}]',
    )
    assert out.previous is not None and out.previous.attributes == []


async def test_load_ontology_never_holds_seed_relations(table: Ontology, fleet: list[int]) -> None:
    await _register(kind="entity_type", name="service", description="x" * 300)
    await _register(name="works_at", cardinality="one")
    await _register(name="closed", status="tombstoned")
    entries = await onto.load_ontology("acme", "eng")
    assert entries == (
        onto.OntologyEntry("entity_type", "service", "x" * onto.DESCRIPTION_CHARS, ""),
        onto.OntologyEntry("relation_verb", "works_at", "", "one"),
    )
    index = await onto.load_relations("acme", "eng")
    assert index.get("closed") is not None and index.get("mentions") is not None


async def test_the_list_merges_the_seed_under_the_namespace(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="fixes", inverse="fixed_by", direction="item:change->item:issue")
    await _register(name="backport_of", status="tombstoned")
    await _register(name="mentions", description="ours")
    await _register(kind="entity_type", name="service")
    listed = {(e.kind, e.name): e for e in await _list(status=None)}
    seed = {d.name for d in relations.seed()}
    assert {n for k, n in listed if k == "relation_verb"} == seed
    assert listed[("relation_verb", "fixes")].origin == "namespace"
    assert listed[("relation_verb", "fixes")].direction == "item:change->item:issue"
    blocks = listed[("relation_verb", "blocks")]
    assert (blocks.origin, blocks.created_by, blocks.updated_at) == (
        "seed",
        "",
        datetime(1970, 1, 1),
    )
    # A namespace entry of a seed name with no relation fields serves the seed's.
    mentions = listed[("relation_verb", "mentions")]
    assert (mentions.origin, mentions.authority_class, mentions.description) == (
        "namespace",
        "lead",
        "ours",
    )
    accepted = await _list()
    assert ("relation_verb", "backport_of") not in {(e.kind, e.name) for e in accepted}
    retired = await _list(status="tombstoned")
    assert [(e.name, e.origin) for e in retired] == [("backport_of", "namespace")]
    assert {e.name for e in await _list(origin="seed")} == seed - {
        "fixes",
        "backport_of",
        "mentions",
    }
    assert [e.name for e in await _list(origin="namespace", kind="relation_verb")] == [
        "fixes",
        "mentions",
    ]
    assert [e.name for e in await _list(kind="entity_type")] == ["service"]
    assert await _list(origin="seed", kind="entity_type") == []
    names = [(e.kind, e.name) for e in await _list(status=None)]
    assert names == sorted(names)


def test_the_audit_subject_holds_before_and_after_without_free_text() -> None:
    previous = {
        "kind": "relation_verb",
        "name": "fixes",
        "status": "accepted",
        "description": "seed text",
        "created_by": "",
        "origin": "seed",
        "inverse": "fixed_by",
        "attributes": [],
    }
    entry = previous | {
        "description": "Ours, with a note.",
        "created_by": "admin@example.com",
        "origin": "namespace",
        "aliases": ["closes"],
        "attributes": [{"name": "sev", "type": "enum", "enum": ["low", "high"], "required": True}],
    }
    subject = onto.register_audit_subject(
        NamespaceRegisterOntologyInput(
            org="acme", namespace="eng", kind="relation_verb", name="fixes"
        ),
        {"previous": previous, "entry": entry},
    )
    assert (subject["kind"], subject["name"], subject["before"]["origin"]) == (
        "relation_verb",
        "fixes",
        "seed",
    )
    after = subject["after"]
    assert after["attributes"] == [["sev", "enum", True, 2]] and after["aliases"] == ["closes"]
    assert after["description_chars"] == len("Ours, with a note.")
    assert len(after["description_sha256"]) == 64 and len(after["attributes_sha256"]) == 64
    text = repr(subject)
    assert "admin@example.com" not in text and "Ours, with" not in text and "high" not in text
    assert "created_by" not in after and "updated_at" not in after
    assert (
        onto.register_audit_subject(
            NamespaceRegisterOntologyInput(
                org="acme", namespace="eng", kind="entity_type", name="svc"
            ),
            {"previous": None, "entry": entry},
        )["before"]
        is None
    )
