"""A record of a schema that declares a link, through `memory.record.write`: every check
of the link refuses before the record is written; a stored record asserts the agent's
lead link under the finding's lease while it is the version of the key its namespace
holds, whatever the writer's label scope admits, reading the record and the owner's links
there with sequential consistency as decision statements, and the link carries the
record's removal entries; a version stored under another name links nothing; a revised
record moves its link and retracts the confirmations of the old one, or of another user's
record; and a failure after the record is stored, a link the store refuses included, says
so. A record of a schema without a link answers as before and reads nothing more."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.auth.machines import ROLLOUT_INCOMPLETE
from server.core import ch
from server.core.errors import OverloadedError, ValidationError
from server.core.naming import shadow_of
from server.knowledge.app import findings, item_links_write
from server.knowledge.domain import mark_notes
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
    person_asserter,
)
from server.memory.app import records
from server.memory.app.records import RecordHead
from server.observability import metrics
from tests.unit.findings_world import (
    AGENT,
    ISSUE_2,
    ISSUE_3,
    NS,
    ORG,
    RETIRED,
    SCHEMA,
    SCHEMA_NAMES,
    World,
    record,
)

LEAD = ("agent:process:bot", "suspected_cause")
KEY = (NS, SCHEMA, "k1")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World().install(monkeypatch)


def write(inp: Any = None) -> Any:
    return asyncio.run(records.write_record(inp if inp is not None else record()))


def confirm(
    world: World,
    owner: str,
    item: str,
    person: str = "ana@example.com",
    removals: tuple[str, ...] = (),
) -> None:
    """A person's confirmation of `owner`'s link from `item`, as the confirm op stores it
    from a record that carries `removals`."""
    a = LinkAssertion(
        "suspected_cause", item, owner, Basis.DECIDED, Authority.STRONG, person_asserter(person)
    )
    writer = Writer(actor=f"human:{person}", source_class="asserted", user_id="bo@example.com")
    ref = ItemRef(ORG, NS, owner, 0, reach_removed=removals)
    asyncio.run(item_links_write.assert_exact(ref, [a], writer=writer))


def nothing_written(world: World) -> bool:
    return not [s for s in world.ch.calls if s.kind == "insert"] and world.links.calls == []


# --- refusals before the write -----------------------------------------------------------


@pytest.mark.parametrize("item", ["not an address", "/issues/2", "", 7])
def test_a_value_that_names_no_item_is_refused_and_nothing_stored(
    world: World, item: object
) -> None:
    with pytest.raises(ValidationError) as refused:
        write(record(item, key="k1"))

    assert refused.value.extra == {"reason": "invalid_address", "field": "fields.item"}
    assert refused.value.message.startswith("Not stored: item holds no item address")
    assert nothing_written(world)


def test_a_key_too_long_to_address_is_refused(world: World) -> None:
    with pytest.raises(ValidationError) as refused:
        write(record(key="k" * 2100))

    assert refused.value.extra == {"reason": "invalid_address", "field": "memory_key"}
    assert nothing_written(world)


def test_a_relation_the_namespace_retired_since_is_refused(world: World) -> None:
    world.link_json = '{"address_field":"item","relation":"old_cause","title_field":"summary"}'
    with pytest.raises(ValidationError) as refused:
        write()

    assert refused.value.extra == {"reason": "relation_retired", "field": "link.relation"}
    assert "a namespace admin registers the schema again" in refused.value.message
    assert nothing_written(world)


def test_a_relation_that_requires_an_attribute_is_refused_and_nothing_stored(
    world: World,
) -> None:
    world.link_json = '{"address_field":"item","relation":"graded_cause","title_field":"summary"}'
    with pytest.raises(ValidationError) as refused:
        write()

    assert refused.value.extra == {"reason": "attribute_missing", "field": "link.relation"}
    assert "it requires an attribute, which a finding does not carry" in refused.value.message
    assert nothing_written(world)


@pytest.mark.parametrize(("schema", "written"), SCHEMA_NAMES)
def test_a_refused_relation_names_the_schema_as_one_quoted_name(
    world: World, schema: str, written: str
) -> None:
    """Fails when the refusal of a record whose schema links by a relation the namespace
    refuses writes the schema's name outside `quoted_name`: the message of
    `memory.record.write` holds it whole between single quotes with a quote mark written
    as its escape, or says the name is not shown."""
    world.link_json = '{"address_field":"item","relation":"graded_cause","title_field":"summary"}'
    with pytest.raises(ValidationError) as refused:
        asyncio.run(records.handle_memory_record_write(record(key="k1", schema=schema)))

    assert refused.value.extra == {"reason": "attribute_missing", "field": "link.relation"}
    assert refused.value.message == (
        f"Not stored: schema {written} links by relation graded_cause: it requires an "
        "attribute, which a finding does not carry; a namespace admin registers the schema "
        "again with another relation."
    )
    assert nothing_written(world)


def test_before_every_replica_writes_links_it_is_refused_and_nothing_stored(
    world: World,
) -> None:
    world.open = False
    with pytest.raises(OverloadedError) as refused:
        write()

    assert (refused.value.message, refused.value.extra) == (
        ROLLOUT_INCOMPLETE,
        {"retry_after_s": 30, "reason": "rollout_incomplete"},
    )
    assert nothing_written(world)


def test_a_relation_index_that_cannot_be_read_stores_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(org: str, namespace: str) -> Any:
        raise ConnectionError("registry unavailable")

    monkeypatch.setattr(findings, "load_relations", unreadable)
    with pytest.raises(ConnectionError):
        write()
    assert nothing_written(world)


# --- a stored finding --------------------------------------------------------------------


def test_a_record_reads_as_the_agents_lead_link_with_its_identity(world: World) -> None:
    out = write()

    owner = world.owner(out.memory_key)
    assert out.finding is not None
    assert out.finding.model_dump() == {
        "relation": "suspected_cause",
        "from_address": ISSUE_2,
        "to_address": owner,
    }
    assert world.live(owner) == [(*LEAD, ISSUE_2, "inferred", "lead")]
    ((row),) = world.links.newest_links().values()
    assert (row["actor"], row["agent"], row["user_id"], row["session_id"]) == (
        AGENT,
        "bot",
        "bo@example.com",
        "s1",
    )
    assert world.taken == [f"finding:{ORG}:{owner}"]


@pytest.mark.parametrize(("declared", "stored"), [(None, "asserted"), ("imported", "imported")])
def test_a_record_s_lead_link_takes_the_class_its_write_declared(
    world: World, declared: str | None, stored: str
) -> None:
    """Fails when a record write that declares a downgrade stores its lead link under
    `asserted`: the link is the record's, and takes the class the record stores."""
    out = write(record().model_copy(update={"source_class": declared}))
    assert out.finding is not None
    ((row),) = world.links.newest_links().values()
    assert row["source_class"] == stored


def test_the_lease_holds_every_read_with_sequential_consistency_as_a_decision(
    world: World,
) -> None:
    write()

    assert {r.what for r in world.reads} == {"heads", "links"}
    assert all(r.sequential and r.decision for r in world.reads)


def test_a_record_of_a_schema_without_a_link_answers_as_before(world: World) -> None:
    world.link_json = ""
    out = write()

    assert out.finding is None
    assert "finding" not in json.loads(out.model_dump_json())
    assert world.reads == [] and world.taken == [] and world.links.calls == []
    assert [s.table for s in world.ch.calls if s.kind == "insert"] == [
        "loom.memory_records",
        "loom.memory_record_fields",
    ]


def test_a_link_this_build_cannot_read_links_nothing_and_stores_the_record(
    world: World,
) -> None:
    world.link_json = '{"relation":'
    out = write()

    assert out.finding is None and world.links.calls == [] and world.reads == []
    assert world.ch.inserted("loom.memory_records")


def test_a_revision_naming_another_item_moves_the_link_and_retracts_its_confirmations(
    world: World,
) -> None:
    first = write(record(key="k1"))
    owner = world.owner(first.memory_key)
    confirm(world, owner, ISSUE_2)
    confirm(world, owner, ISSUE_2, person="cy@example.com")

    write(record(ISSUE_3, key="k1"))

    assert world.live(owner) == [(*LEAD, ISSUE_3, "inferred", "lead")]


@pytest.mark.parametrize(("first", "named"), [(None, ""), ("imported", "imported")])
def test_a_revision_names_the_class_of_the_record_it_folded(
    world: World, first: str | None, named: str
) -> None:
    """Fails when the fold reads a record written in Loom as copied, so a revision of one
    fences its `fold`, or reads a copied record as Loom's own. The revision states every
    field, so it keeps no value of the record it replaces and stores its own class."""
    write(record(key="k1").model_copy(update={"source_class": first}))

    out = write(record(key="k1", summary="Still the retry loop."))

    assert out.fold and out.source_class == named
    assert (head := world.head((NS, SCHEMA, "k1"))) is not None
    assert head.source_class == "asserted"


def test_a_revision_naming_the_same_item_keeps_its_confirmation(world: World) -> None:
    first = write(record(key="k1"))
    owner = world.owner(first.memory_key)
    confirm(world, owner, ISSUE_2)

    write(record(key="k1", summary="Still the retry loop."))

    assert world.live(owner) == [
        (*LEAD, ISSUE_2, "inferred", "lead"),
        ("person:ana@example.com", "suspected_cause", ISSUE_2, "decided", "strong"),
    ]


def test_a_revision_by_another_user_retracts_the_confirmation_of_the_earlier_record(
    world: World,
) -> None:
    """A confirmation carries the user of the record it confirmed, whom a user erasure
    reaches it by: the same user's write in another session keeps it, and another user's
    write of the key retracts it, the tombstone keeping the earlier user."""
    first = write(record(key="k1"))
    owner = world.owner(first.memory_key)
    confirm(world, owner, ISSUE_2)
    confirmed = ("person:ana@example.com", "suspected_cause", ISSUE_2, "decided", "strong")

    write(record(key="k1").model_copy(update={"session_id": "s2"}))
    assert world.live(owner) == [(*LEAD, ISSUE_2, "inferred", "lead"), confirmed]

    write(record(key="k1").model_copy(update={"user_id": "cy@example.com"}))

    assert world.live(owner) == [(*LEAD, ISSUE_2, "inferred", "lead")]
    assert sorted(
        (r["asserter"], r["user_id"], bool(r["removed"]))
        for r in world.links.newest_links().values()
    ) == [
        ("agent:process:bot", "cy@example.com", False),
        ("person:ana@example.com", "bo@example.com", True),
    ]


@pytest.mark.parametrize("item", [ISSUE_3, "no address"])
def test_a_record_a_later_write_of_the_key_overtook_asserts_nothing(
    world: World, item: str
) -> None:
    """The head read under the lease names another record of the key, which a later
    write stored first: that write links the key under its own writer, so this one
    asserts nothing and answers no finding, whatever the later record names."""
    key = (NS, SCHEMA, "k1")
    world.on_take.append(lambda: world.put_head(key, item, record_id="later"))

    out = write(record(key="k1"))

    assert out.finding is None and world.links.calls == []
    assert "finding" not in json.loads(out.model_dump_json())


def test_a_record_no_longer_active_under_the_lease_asserts_nothing(world: World) -> None:
    """The head read under the lease finds no active record of the key (an erasure or a
    status change since the store): nothing is asserted for a record that is gone."""
    world.answer_heads = lambda keys: {}

    out = write(record(key="k1"))

    assert out.finding is None and world.links.calls == []
    assert [r.what for r in world.reads] == ["heads"]


def test_a_replica_without_the_record_cannot_move_the_link_back(world: World) -> None:
    """A replica that has not received the record answers the previous one unless the
    read is sequential: the lease's read sees the new record, so the new item is asserted
    as the record's own and the old item's confirmation is retracted."""
    first = write(record(key="k1"))
    owner = world.owner(first.memory_key)
    confirm(world, owner, ISSUE_2)
    previous = world.head((NS, SCHEMA, "k1"))
    assert previous is not None

    def lagging(keys: Any) -> dict[Any, RecordHead]:
        if not ch.sequential_reads_active():
            return {k: previous for k in keys}
        return {k: h for k in keys if (h := world.head(k)) is not None}

    world.answer_heads = lagging
    out = write(record(ISSUE_3, key="k1"))

    assert out.finding is not None and out.finding.from_address == ISSUE_3
    assert world.live(owner) == [(*LEAD, ISSUE_3, "inferred", "lead")]


# --- after the record is stored ----------------------------------------------------------


def test_a_lease_held_elsewhere_answers_busy_and_the_record_stands(world: World) -> None:
    world.busy.add(f"finding:{ORG}:{world.owner('k1')}")
    with pytest.raises(OverloadedError) as refused:
        write(record(key="k1"))

    assert refused.value.extra == {"retry_after_s": 1, "reason": "finding_busy"}
    assert refused.value.message == mark_notes.refusal_text("finding_busy_stored")
    assert refused.value.message.startswith("The record is stored")
    assert len(world.active((NS, SCHEMA, "k1"))) == 1 and world.links.calls == []


def test_a_link_store_error_answers_unlinked_and_writing_again_links_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = item_links_write.assert_links

    async def failing(*_: Any, **__: Any) -> Any:
        raise ConnectionError("link store unavailable")

    monkeypatch.setattr(item_links_write, "assert_links", failing)
    with pytest.raises(OverloadedError) as refused:
        write(record(key="k1"))

    assert refused.value.extra == {"retry_after_s": 1, "reason": "finding_unlinked"}
    assert refused.value.message.startswith("The record is stored")
    assert len(world.active((NS, SCHEMA, "k1"))) == 1

    monkeypatch.setattr(item_links_write, "assert_links", real)
    out = write(record(key="k1"))

    assert len(world.active((NS, SCHEMA, "k1"))) == 1
    assert out.finding is not None
    assert world.live(world.owner("k1")) == [(*LEAD, ISSUE_2, "inferred", "lead")]


def test_a_relation_retired_under_the_lease_answers_unlinked_and_the_record_stands(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link store refuses a relation the namespace retired after the write checked
    it: the record stands, the write answers 503 `finding_unlinked`, and no finding is
    counted written."""
    events: list[str] = []
    monkeypatch.setattr(metrics, "record_finding", lambda e, r: events.append(e))

    async def retired(org: str, namespace: str) -> Any:
        return RETIRED

    monkeypatch.setattr(item_links_write, "load_relations", retired)
    with pytest.raises(OverloadedError) as refused:
        write(record(key="k1"))

    assert refused.value.extra == {"retry_after_s": 1, "reason": "finding_unlinked"}
    assert refused.value.message == mark_notes.refusal_text("finding_unlinked")
    assert refused.value.message.startswith("The record is stored")
    assert len(world.active((NS, SCHEMA, "k1"))) == 1
    assert world.live(world.owner("k1")) == [] and events == []


def prepared(world: World, key: str = "k1") -> findings.Finding:
    """The finding a record write of `key` naming ISSUE_2 asserts once it is stored."""
    finding = asyncio.run(findings.prepare(record(key=key), world.link_json, key))
    assert finding is not None
    return finding


def test_a_stored_record_s_link_carries_its_removal_entries(world: World) -> None:
    """Fails when a finding's link is stored without the entries of the record it was
    asserted from: a reader the record is hidden from would be served the link row."""
    removals = ("ops#1:everyone",)
    out = asyncio.run(records.write_record(record(key="k1"), removals=removals))

    assert out.finding is not None
    ((row),) = world.links.newest_links().values()
    assert (row["namespace"], row["label_set_id"], row["reach_removed"]) == (NS, 0, list(removals))


@pytest.mark.parametrize("name", [shadow_of(NS), "eng-alice"])
def test_a_version_stored_under_another_name_links_nothing(world: World, name: str) -> None:
    """A version the namespace's derived shadow holds, or one stored in the writer's own
    scope, is no version of the namespace: its write asserts nothing and answers no
    finding, and the namespace's own version keeps its link as it was."""
    shared = write(record(key="k1"))
    owner = world.owner(shared.memory_key)
    calls = len(world.links.calls)
    world.put_head((name, SCHEMA, "k1"), ISSUE_3, record_id="elsewhere")

    assert asyncio.run(findings.record_written(prepared(world), record_id="elsewhere")) is None

    assert len(world.links.calls) == calls
    assert world.live(owner) == [(*LEAD, ISSUE_2, "inferred", "lead")]


def test_a_namespace_holding_no_version_links_nothing(world: World) -> None:
    """Only the shadow holds the key: nothing is asserted, so no reader is shown a link of
    a key the namespace holds no version of."""
    world.put_head((shadow_of(NS), SCHEMA, "k1"), ISSUE_2, record_id="shadowed")

    assert asyncio.run(findings.record_written(prepared(world), record_id="shadowed")) is None
    assert world.links.calls == []


def test_a_record_hidden_from_its_writer_still_retracts_another_user_s_confirmation(
    world: World,
) -> None:
    """Fails when the record write decides under its writer's label scope: a record that
    carries a removal the writer no longer holds would leave the earlier record's link and
    another user's confirmation live, which a reader who holds the entry resolves against
    the new record. The write decides on the record whatever its writer may read, and the
    link carries the record's removal entries."""
    first = write(record(key="k1"))
    owner = world.owner(first.memory_key)
    confirm(world, owner, ISSUE_2)
    removals = ("ops#1:everyone",)
    world.on_take.append(lambda: world.hidden.update(r["record_id"] for r in world.active(KEY)))
    by_cy = record(key="k1").model_copy(update={"user_id": "cy@example.com"})

    out = asyncio.run(records.write_record(by_cy, removals=removals))

    assert out.finding is not None
    assert world.live(owner) == [(*LEAD, ISSUE_2, "inferred", "lead")]
    rows = world.links.newest_links().values()
    assert sorted((r["asserter"], r["user_id"], bool(r["removed"])) for r in rows) == [
        ("agent:process:bot", "cy@example.com", False),
        ("person:ana@example.com", "bo@example.com", True),
    ]
    (lead,) = (r for r in rows if not r["removed"])
    assert lead["reach_removed"] == list(removals)


@pytest.mark.parametrize(
    "after", [("ops#1:everyone", "hr#2:everyone"), ()], ids=["added", "dropped"]
)
def test_a_rewrite_with_other_removal_entries_moves_them_onto_every_row_it_keeps(
    world: World, after: tuple[str, ...]
) -> None:
    """Fails when the same writer's rewrite naming the same item leaves the finding's rows
    with the earlier record's removal entries: an equal assertion writes no row, so a
    dropped entry would keep the link hidden from a reader the record now admits. The
    agent's link and the confirmation the rewrite keeps take the new record's entries,
    each keeping its writer."""
    before = ("ops#1:everyone",)
    first = asyncio.run(records.write_record(record(key="k1"), removals=before))
    owner = world.owner(first.memory_key)
    confirm(world, owner, ISSUE_2, removals=before)

    rewrite = record(key="k1", summary="Still the retry loop.")
    asyncio.run(records.write_record(rewrite, removals=after))

    rows = world.links.newest_links().values()
    assert sorted(
        (r["asserter"], r["actor"], bool(r["removed"]), r["reach_removed"]) for r in rows
    ) == [
        ("agent:process:bot", AGENT, False, list(after)),
        ("person:ana@example.com", "human:ana@example.com", False, list(after)),
    ]


def test_a_rewrite_with_the_same_removal_entries_writes_no_link_row(world: World) -> None:
    """Rows already under the record's entries are not written again."""
    removals = ("ops#1:everyone",)
    first = asyncio.run(records.write_record(record(key="k1"), removals=removals))
    confirm(world, world.owner(first.memory_key), ISSUE_2, removals=removals)
    calls = len(world.links.calls)

    rewrite = record(key="k1", summary="Still the retry loop.")
    asyncio.run(records.write_record(rewrite, removals=removals))

    assert len(world.links.calls) == calls
