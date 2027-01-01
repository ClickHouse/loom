"""`knowledge.links.confirm`: a person who administers the namespace adds their decided
assertion of a finding's link, carrying the record's identity tuple and removal entries.
Every finding the caller cannot confirm because it is not there for them, a record their
label scope hides or only the namespace's derived shadow holds included, answers one 404,
before the lease or under it; the record is read under the finding's lease with
sequential consistency, so a rewrite that moved the link answers 409 `finding_changed`; a
relation refused now, before the lease or by the link store under it, confirms nothing;
an agent, MCP and a token bounded below the namespace are refused."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

import pytest

from server.core import label_scope
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain import relations
from server.identity.domain.read_scope import NARROW_REFUSED_OPS, honours_read_scope
from server.identity.domain.relations import AttributeDef, RelationDef
from server.knowledge.api.models_findings import KnowledgeLinksConfirmInput
from server.knowledge.app import findings, item_links_write
from server.knowledge.domain import mark_notes
from server.memory.app import records
from server.memory.app.records import RecordHead
from server.observability import metrics
from tests.unit.findings_world import (
    ISSUE_2,
    ISSUE_3,
    NS,
    ORG,
    PERSON,
    RETIRED,
    SCHEMA,
    SCHEMA_NAMES,
    World,
    record,
)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World().install(monkeypatch)


def stored(
    world: World, item: str = ISSUE_2, key: str = "k1", removals: tuple[str, ...] = ()
) -> str:
    """A finding the agent wrote, its record carrying `removals`; its address."""
    world.actor = "process:bot"
    written = record(item, key=key, schema=world.schema)
    asyncio.run(records.write_record(written, removals=removals))
    world.actor = PERSON
    world.reads.clear()
    return world.owner(key)


def record_ids(world: World, key: str = "k1") -> set[str]:
    return {r["record_id"] for r in world.active((NS, SCHEMA, key))}


def confirm(finding: str, from_address: str = ISSUE_2, namespace: str = NS) -> Any:
    return asyncio.run(
        findings.handle_knowledge_links_confirm(
            KnowledgeLinksConfirmInput(
                org=ORG, namespace=namespace, finding=finding, from_address=from_address
            )
        )
    )


def test_a_person_confirms_the_link_with_the_records_identity(world: World) -> None:
    owner = stored(world)
    out = confirm(owner)

    assert out.model_dump() == {
        "finding": owner,
        "relation": "suspected_cause",
        "from_address": ISSUE_2,
        "to_address": owner,
        "basis": "decided",
        "authority": "strong",
        "asserters": ["agent:process:bot", "person:human:ana@example.com"],
        "written": True,
    }
    assert world.live(owner) == [
        ("agent:process:bot", "suspected_cause", ISSUE_2, "inferred", "lead"),
        ("person:human:ana@example.com", "suspected_cause", ISSUE_2, "decided", "strong"),
    ]
    person = next(
        r for r in world.links.newest_links().values() if r["asserter"].startswith("person:")
    )
    assert (person["actor"], person["agent"], person["user_id"], person["session_id"]) == (
        PERSON,
        "bot",
        "bo@example.com",
        "s1",
    )
    assert world.taken[-1] == f"finding:{ORG}:{owner}"


def test_a_second_confirmation_writes_nothing_and_is_counted_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = stored(world)
    events: list[str] = []
    monkeypatch.setattr(metrics, "record_finding", lambda e, r: events.append(e))
    confirm(owner)
    calls = len(world.links.calls)

    again = confirm(owner)

    assert again.written is False and len(world.links.calls) == calls
    assert events == ["confirmed"]


def test_a_repeat_after_the_users_rewrite_from_another_session_takes_its_identity(
    world: World,
) -> None:
    owner = stored(world)
    confirm(owner)
    world.actor = "process:bot"
    later = record(key="k1", summary="The retry loop drops the last page.")
    asyncio.run(records.write_record(later.model_copy(update={"session_id": "s2"})))
    world.actor = PERSON

    again = confirm(owner)

    assert again.written is True
    person = next(
        r for r in world.links.newest_links().values() if r["asserter"].startswith("person:")
    )
    assert (person["user_id"], person["session_id"]) == ("bo@example.com", "s2")


def test_a_lead_only_relation_stays_a_lead(world: World) -> None:
    world.link_json = '{"address_field":"item","relation":"hints","title_field":"summary"}'
    owner = stored(world)

    assert confirm(owner).authority == "lead"


def test_the_reads_are_sequential_decisions(world: World) -> None:
    """The record read before the lease, and the record and links reads under it."""
    owner = stored(world)
    confirm(owner)

    assert [r.what for r in world.reads][:2] == ["heads", "heads"]
    assert {r.what for r in world.reads} == {"heads", "links"}
    assert all(r.sequential and r.decision for r in world.reads)


def test_the_confirmation_carries_the_records_removal_entries(world: World) -> None:
    """Fails when a confirmation is stored without the entries of the record it confirms:
    a reader the record is hidden from would be served the person's link row."""
    removals = ("ops#1:everyone",)
    owner = stored(world, removals=removals)

    confirm(owner)

    person = next(
        r for r in world.links.newest_links().values() if r["asserter"].startswith("person:")
    )
    assert (person["namespace"], person["label_set_id"], person["reach_removed"]) == (
        NS,
        0,
        list(removals),
    )


@pytest.mark.parametrize(
    "case",
    [
        "other namespace",
        "hidden record",
        "shadow only",
        "unparsable",
        "inactive schema",
        "no schema",
        "no record",
    ],
)
def test_every_missing_finding_answers_one_404(world: World, case: str) -> None:
    owner = stored(world)
    finding = owner
    if case == "hidden record":
        world.hidden |= record_ids(world)
    elif case == "shadow only":
        world.superseded |= record_ids(world)
        world.put_head((shadow_of(NS), SCHEMA, "k1"), ISSUE_2, record_id="shadowed")
    elif case == "other namespace":
        finding = owner.replace(f"record:{NS}/", "record:ops/")
    elif case == "unparsable":
        finding = owner + "/extra"
    elif case == "inactive schema":
        world.schema_status = "proposed"
    elif case == "no schema":
        world.schema_status = None
    else:
        finding = world.owner("k-missing")
    calls, taken = len(world.links.calls), len(world.taken)

    with pytest.raises(NotFoundError) as missing:
        confirm(finding)

    assert missing.value.to_detail() == {
        "code": "RESOURCE_NOT_FOUND",
        "message": "No such finding in this namespace.",
    }
    assert len(world.links.calls) == calls
    assert len(world.taken) == taken, "a finding not there for the caller takes no lease"


def test_a_repeat_confirmation_moves_the_records_removal_entries_onto_the_finding(
    world: World,
) -> None:
    """Fails when a confirmation that asserts nothing new leaves the finding's rows with the
    removal entries they were written under. The record's changed since (under Postgres a
    record takes those of its writer's memory row, which changes apart from it), and a row
    that keeps a dropped entry is hidden from a reader the record now admits. The person's
    row and the agent's link take the record's entries, each keeping its writer, and the
    repeat still answers `written: false`."""
    owner = stored(world, removals=("ops#1:everyone",))
    assert confirm(owner).written is True
    for r in world.active((NS, SCHEMA, "k1")):
        r["reach_removed"] = []

    assert confirm(owner).written is False

    rows = world.links.newest_links().values()
    assert sorted((r["asserter"], r["actor"], r["reach_removed"]) for r in rows) == [
        ("agent:process:bot", "process:bot", []),
        ("person:human:ana@example.com", PERSON, []),
    ]


def test_a_namespace_the_label_scope_may_narrow_confirms_a_record_it_admits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace that holds some row the person's label scope leaves out
    refuses every finding of it: the record is judged by its own entries, and one that
    carries none of those the scope leaves out is confirmed."""
    owner = stored(world)

    async def narrowed(org: str, targets: Iterable[str] | None) -> LabelScope:
        named = tuple(sorted(targets or ()))
        return LabelScope(targets=named, unheld={ns: ("team#1:everyone",) for ns in named})

    monkeypatch.setattr(label_scope, "scope", narrowed)

    assert confirm(owner).written is True
    assert world.live(owner) == [
        ("agent:process:bot", "suspected_cause", ISSUE_2, "inferred", "lead"),
        ("person:human:ana@example.com", "suspected_cause", ISSUE_2, "decided", "strong"),
    ]


def test_a_record_hidden_under_the_lease_answers_the_same_404(world: World) -> None:
    """The record is hidden from the caller by the time the lease is held (a grant
    revoked meanwhile): the read under the lease answers as for a missing finding, and
    never a 409 naming what the hidden version holds."""
    owner = stored(world)
    stored(world, ISSUE_3)
    world.on_take.append(lambda: world.hidden.update(record_ids(world)))
    calls = len(world.links.calls)

    with pytest.raises(NotFoundError) as missing:
        confirm(owner, ISSUE_2)

    assert missing.value.message == "No such finding in this namespace."
    assert len(world.links.calls) == calls


def test_a_schema_without_a_link_is_no_finding(world: World) -> None:
    owner = stored(world)
    world.link_json = ""

    with pytest.raises(ValidationError) as refused:
        confirm(owner)

    assert refused.value.extra == {"reason": "not_a_finding"}


def test_a_finding_that_now_names_another_item_answers_changed(world: World) -> None:
    owner = stored(world)
    stored(world, ISSUE_3)
    calls = len(world.links.calls)

    with pytest.raises(PreconditionFailedError) as changed:
        confirm(owner, ISSUE_2)

    assert (changed.value.extra["reason"], changed.value.extra["current_address"]) == (
        "finding_changed",
        ISSUE_3,
    )
    assert changed.value.message.startswith(f"The finding now names {ISSUE_3}, not {ISSUE_2}")
    assert len(world.links.calls) == calls


@pytest.mark.parametrize(("schema", "written"), SCHEMA_NAMES)
def test_a_relation_that_now_requires_an_attribute_confirms_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, schema: str, written: str
) -> None:
    """Fails too when the refusal writes the schema's name outside `quoted_name`: the
    message holds it whole between single quotes with a quote mark written as its escape,
    or says the name is not shown."""
    world.schema = schema
    owner = stored(world)
    graded = relations.index(
        [
            RelationDef(
                "suspected_cause",
                from_types=("item",),
                to_types=("item:record",),
                attributes=(AttributeDef("severity", "keyword", required=True),),
            )
        ]
    )

    async def registry(org: str, namespace: str) -> relations.RelationIndex:
        return graded

    monkeypatch.setattr(findings, "load_relations", registry)
    calls = len(world.links.calls)

    with pytest.raises(ValidationError) as refused:
        confirm(owner)

    assert refused.value.extra == {"reason": "attribute_missing", "field": "link.relation"}
    assert refused.value.message == (
        f"Nothing was confirmed: schema {written} links by relation suspected_cause: it "
        "requires an attribute, which a finding does not carry."
    )
    assert len(world.links.calls) == calls


def test_a_relation_the_link_store_refuses_under_the_lease_confirms_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace retired the relation after the confirmation checked it: the link
    store refuses the assertion, and the answer is the refusal, not `written: false`."""
    owner = stored(world)
    events: list[str] = []
    monkeypatch.setattr(metrics, "record_finding", lambda e, r: events.append(e))

    async def retired(org: str, namespace: str) -> relations.RelationIndex:
        return RETIRED

    monkeypatch.setattr(item_links_write, "load_relations", retired)
    calls = len(world.links.calls)

    with pytest.raises(ValidationError) as refused:
        confirm(owner)

    assert refused.value.extra == {"reason": "relation_retired", "field": "link.relation"}
    assert refused.value.message.startswith("Nothing was confirmed")
    assert len(world.links.calls) == calls and events == ["refused"]
    assert world.live(owner) == [
        ("agent:process:bot", "suspected_cause", ISSUE_2, "inferred", "lead")
    ]


def test_a_lagging_replica_cannot_let_a_moved_finding_be_confirmed(world: World) -> None:
    """A replica without the rewrite answers the old item to a plain read; the reads are
    sequential, see the rewrite and refuse."""
    owner = stored(world)
    old = world.head((NS, SCHEMA, "k1"))
    stored(world, ISSUE_3)
    calls = len(world.links.calls)

    def lagging(keys: Any) -> dict[Any, RecordHead]:
        from server.core import ch

        if not ch.sequential_reads_active():
            return {k: old for k in keys}
        return {k: h for k in keys if (h := world.head(k)) is not None}

    world.answer_heads = lagging
    with pytest.raises(PreconditionFailedError):
        confirm(owner, ISSUE_2)
    assert len(world.links.calls) == calls


def test_a_rewrite_holding_the_lease_first_is_seen_after_the_wait(world: World) -> None:
    owner = stored(world)
    key = (NS, SCHEMA, "k1")
    world.on_take.append(lambda: world.put_head(key, ISSUE_3, record_id="later"))
    calls = len(world.links.calls)

    with pytest.raises(PreconditionFailedError) as changed:
        confirm(owner, ISSUE_2)

    assert changed.value.extra["current_address"] == ISSUE_3
    assert len(world.links.calls) == calls


def test_a_rewrite_after_the_confirmation_retracts_it(world: World) -> None:
    owner = stored(world)
    confirm(owner)

    stored(world, ISSUE_3)

    assert world.live(owner) == [
        ("agent:process:bot", "suspected_cause", ISSUE_3, "inferred", "lead")
    ]


def test_a_lease_held_elsewhere_confirms_nothing(world: World) -> None:
    owner = stored(world)
    world.busy.add(f"finding:{ORG}:{owner}")
    calls = len(world.links.calls)

    with pytest.raises(OverloadedError) as busy:
        confirm(owner)

    assert busy.value.extra == {"retry_after_s": 1, "reason": "finding_busy"}
    assert busy.value.message == (
        "Another write of this finding is in progress; nothing was confirmed. Try again in a "
        "second."
    )
    assert busy.value.message == mark_notes.refusal_text("finding_busy_confirm")
    assert len(world.links.calls) == calls


@pytest.mark.parametrize(("actor", "transport"), [("process:bot", "http"), (PERSON, "mcp")])
def test_an_agent_or_an_mcp_call_is_refused(world: World, actor: str, transport: str) -> None:
    owner = stored(world)
    world.actor, world.transport = actor, transport
    calls = len(world.links.calls)

    with pytest.raises(AuthInsufficientError) as refused:
        confirm(owner)

    assert refused.value.extra == {"reason": "person_only", "refused_action": "link_confirm"}
    assert "`loom call knowledge.links.confirm`" in refused.value.message
    assert len(world.links.calls) == calls


def test_a_token_bounded_below_the_namespace_never_reaches_the_handler() -> None:
    assert "knowledge.links.confirm" in NARROW_REFUSED_OPS
    assert honours_read_scope("knowledge.links.confirm") is False
