"""Person addresses chosen on the real schema, in this process: a chat member's verified
email, a meeting participant's verified email and a tracker author's identity linked by
its store id (the person keys of the record the tracker's identity stream keyed by it)
are served one person address, the oldest record the reader can read; a reader of one
of the holders' namespaces gets that namespace's oldest holder on all three and never
the other's; a key two records of one origin hold resolves nobody; and the address gives
back the keys a filter by it matches. `knowledge.get` of a meeting whose participants
hold those keys serves a reader who cannot read a holder's namespace the answer, byte for
byte and with the same `degraded`, it serves where that holder does not exist.

A defect these fail on: a bind the server refuses (the namespace and kind pairs, the
keys, the decision ends), a holders read that leaves out the history window or the
person keys, keys that differ from the ones the record writer stores for the same email,
and an answer that shows a holder its reader cannot read, by its address or by any
other difference.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import machines
from server.core import keyed_hash
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import item_links_write
from server.knowledge.app.document_reads import handle_knowledge_get
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.transcripts import Entry, recording_turn_map
from server.knowledge.store import discussion_turns, documents
from server.memory.app import entity_records, person_identity
from server.memory.domain.entity_kinds import EntitySpec, MatchKeySpec, record_input
from server.memory.domain.person_identity import PersonIdentity, email_keys
from server.memory.domain.provenance import cli_actor
from server.memory.store import entity_records as records_store
from server.observability import degradations
from server.settings import settings
from tests.integration import _in_process
from tests.integration._resources import unique_org
from tests.unit.document_admission import admitting
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

PEOPLE, HR = "people", "people-hr"
KIND = "member"
MEMBER = EntitySpec(
    key_pattern="[A-Z0-9]{2,20}",
    names=["name"],
    match_keys=[MatchKeySpec(name="email", contact=True)],
    person=True,
)
ACTOR = cli_actor("entity-import")
ANA = "ana@example.com"
BO = "bo@example.com"
TEAM = "team"
MEETING = "https://meetings.example.com/m/weekly"
WHEN = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)


@pytest.fixture
def writable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fleet's and the link writers' gates open (their own tests check them) and a
    test entity hash key, so no case draws the deployment's."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at_cached", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


async def _put(org: str, ns: str, origin: str, key: str, **values: list[str]) -> None:
    record = record_input(org, KIND, MEMBER, key=key, names=["Ana"], match_values=values)
    out = await entity_records.put_records(
        org, ns, KIND, origin, [record], actor=ACTOR, source_class="external"
    )
    assert out.written == 1, out


def _kinds(ch_client: Any, org: str) -> None:
    ch_client.insert(
        "loom.namespace_ontology",
        [
            [org, ns, "entity_type", KIND, "accepted", MEMBER.model_dump_json()]
            for ns in (PEOPLE, HR)
        ],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )


def _reader(org: str, *namespaces: str) -> Any:
    return acting_as(principal("viewer", org=org, namespaces=namespaces, service_account=False))


@pytest.mark.usefixtures("writable")
async def test_one_person_across_tools_is_served_one_address_within_the_reach(
    ch_client: Any,
) -> None:
    org = unique_org("person-addresses")
    _kinds(ch_client, org)
    async with _in_process.stores():
        # written oldest first: the directory's record, then each tool's identity stream's
        await _put(org, HR, "catalog:hr/list", "A00HR", email=[ANA])
        await _put(org, PEOPLE, "stream:chat", "A01CHAT", email=[ANA])
        await _put(org, PEOPLE, "stream:meetings", "B01MEET", email=[ANA])
        await _put(org, PEOPLE, "stream:tracker", "C01TRK", email=[ANA])
        linked = await records_store.store_id_records(
            org,
            PEOPLE,
            [KIND],
            ["C01TRK"],
            origin="stream:tracker",
            history_days=settings.knowledge_entity_catalog_history_days,
        )
        email = PersonIdentity(tuple(email_keys(org, [ANA])))
        identities = [email, email, PersonIdentity(linked["C01TRK"])]
        with _reader(org, PEOPLE, HR):
            both = await person_identity.addresses(org, identities)
            keys = await person_identity.keys_of_address(org, "entity:member/A01CHAT")
        with _reader(org, PEOPLE):
            one = await person_identity.addresses(org, identities)
            hidden = await person_identity.keys_of_address(org, "entity:member/A00HR")
    assert linked["C01TRK"] == email.keys
    assert both == ["entity:member/A00HR"] * 3
    assert one == ["entity:member/A01CHAT"] * 3
    assert keys == email and hidden is None


@pytest.mark.usefixtures("writable")
async def test_a_key_two_records_of_one_origin_hold_resolves_nobody(ch_client: Any) -> None:
    org = unique_org("person-reused")
    _kinds(ch_client, org)
    async with _in_process.stores():
        await _put(org, PEOPLE, "stream:chat", "A01TEAM", email=["team@example.com"])
        await _put(org, PEOPLE, "stream:chat", "A02TEAM", email=["team@example.com"])
        with _reader(org, PEOPLE, HR):
            got = await person_identity.addresses(
                org, [PersonIdentity(tuple(email_keys(org, ["team@example.com"])))]
            )
    assert got == [None]


async def _meeting(org: str) -> None:
    """A meeting in TEAM whose participants hold the keys of their verified emails, as a
    sync write stamps them."""
    people = [
        Participant(name, email, f"U{n}", email_verified=True)
        for n, (name, email) in enumerate((("Ana", ANA), ("Bo", BO)))
    ]
    text, tm = recording_turn_map(
        [Entry(0.0, 1.5, "Ana", "the plan holds"), Entry(2.0, 3.5, "Bo", "agreed")],
        recording_start=WHEN,
        item_time=WHEN,
        participants=people,
    )
    tm = replace(
        tm,
        participants=tuple(
            replace(p, person_keys=tuple(email_keys(org, [p.email]))) for p in tm.participants
        ),
    )
    row = documents.build_document_row(
        prior=None,
        org=org,
        namespace=TEAM,
        source_uri=MEETING,
        doc_id="00000000-0000-4000-8000-000000000001",
        title="Weekly",
        content=text,
        metadata=json.dumps({"ingested_format": "transcript"}),
        version=time.time_ns(),
        revision=1,
        ingested_at=WHEN.replace(tzinfo=None),
    )
    await documents.insert_one(row, admission=admitting(row), over=0)
    doc = await documents.get_one(org, TEAM, MEETING)
    assert doc is not None
    await discussion_turns.write_turn_maps([(doc, tm)])


async def _get(org: str, *namespaces: str) -> tuple[Any, list[str]]:
    """The meeting's `knowledge.get` answer for a viewer of `namespaces`, and its
    `degraded` notes."""
    degradations.begin()
    with _reader(org, *namespaces):
        out = await handle_knowledge_get(
            KnowledgeGetInput(org=org, namespace=TEAM, source_uri=MEETING)
        )
    return out, degradations.current()


@pytest.mark.usefixtures("writable")
async def test_knowledge_get_shows_no_trace_of_a_holder_the_reader_cannot_read(
    ch_client: Any,
) -> None:
    # Both orgs hold the meeting and Ana's record in `people`; only `held` also holds the
    # older directory records of Ana and Bo in `people-hr`.
    held, absent = unique_org("person-get-held"), unique_org("person-get-absent")
    for org in (held, absent):
        _kinds(ch_client, org)
    async with _in_process.stores():
        await _put(held, HR, "catalog:hr/list", "A00HR", email=[ANA])
        await _put(held, HR, "catalog:hr/list", "B00HR", email=[BO])
        for org in (held, absent):
            await _put(org, PEOPLE, "stream:chat", "A01CHAT", email=[ANA])
            await _meeting(org)
        both = await _get(held, TEAM, PEOPLE, HR)
        one = await _get(held, TEAM, PEOPLE)
        none = await _get(absent, TEAM, PEOPLE)

    def persons(answer: tuple[Any, list[str]]) -> list[tuple[str, str | None]]:
        return [(p.name, p.person) for p in answer[0].discussion.participants]

    assert persons(both) == [("Ana", "entity:member/A00HR"), ("Bo", "entity:member/B00HR")]
    # the readable holder stands for Ana, Bo has none, and nothing else differs
    assert persons(one) == [("Ana", "entity:member/A01CHAT"), ("Bo", None)]
    assert one[0].model_dump_json() == none[0].model_dump_json()
    assert one[1] == none[1] == []
