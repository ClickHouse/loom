"""Person addresses chosen on the real schema, in this process: a chat member's verified
email, a meeting participant's verified email and a tracker author's identity linked by
its store id (the person keys of the record the tracker's identity stream keyed by it)
are served one person address, the oldest record the reader can read; a reader of one
of the holders' namespaces gets that namespace's oldest holder on all three and never
the other's; a key two records of one origin hold resolves nobody; and the address gives
back the keys a filter by it matches.

A defect these fail on: a bind the server refuses (the namespace and kind pairs, the
keys), a holders read that leaves out the history window or the person keys, and keys
that differ from the ones the record writer stores for the same email.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import machines
from server.core import keyed_hash
from server.knowledge.app import item_links_write
from server.memory.app import entity_records, person_identity
from server.memory.domain.entity_kinds import EntitySpec, MatchKeySpec, record_input
from server.memory.domain.person_identity import PersonIdentity, email_keys
from server.memory.domain.provenance import cli_actor
from server.memory.store import entity_records as records_store
from server.settings import settings
from tests.integration import _in_process
from tests.integration._resources import unique_org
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
