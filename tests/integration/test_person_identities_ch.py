"""Person identities drawn on the real schema, in this process: a chat member whose own
upstream id keys a person record of the source's identity stream gets that record's
person keys, with its verified email's; a record holding names only, a record another
origin keyed by the same id and a participant with a name alone give nothing.

A defect these fail on: a bind the server refuses (the kinds, the keys), a store id read
that leaves out the origin, the namespace or the history window, and person keys that
differ from the ones the record writer stores for the same email.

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
from server.memory.domain.person_identity import (
    IdentityScope,
    ParticipantRef,
    PersonIdentity,
    email_keys,
)
from server.memory.domain.provenance import cli_actor
from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "people"
KIND = "member"
MEMBER = EntitySpec(
    key_pattern="[A-Z0-9]{2,20}",
    names=["name"],
    match_keys=[MatchKeySpec(name="email", contact=True)],
    person=True,
)
ACTOR = cli_actor("entity-import")
SCOPE = IdentityScope(NS, "chat")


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


async def _put(org: str, origin: str, key: str, **values: list[str]) -> None:
    record = record_input(org, KIND, MEMBER, key=key, names=["Ada"], match_values=values)
    out = await entity_records.put_records(
        org, NS, KIND, origin, [record], actor=ACTOR, source_class="external"
    )
    assert out.written == 1, out


def _member(store_id: str, email: str = "") -> ParticipantRef:
    return ParticipantRef(
        "Ada", email=email, email_verified=bool(email), store_id=store_id, store_kind="slack"
    )


@pytest.mark.usefixtures("writable")
async def test_a_member_is_keyed_by_its_own_record_and_email_never_by_a_name(
    ch_client: Any,
) -> None:
    org = unique_org("person-identities")
    ch_client.insert(
        "loom.namespace_ontology",
        [[org, NS, "entity_type", KIND, "accepted", MEMBER.model_dump_json()]],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )
    async with _in_process.stores():
        await _put(org, SCOPE.origin, "U01ADA", email=["ada@example.com"])
        await _put(org, SCOPE.origin, "U02NAMES")
        await _put(org, "catalog:hr/list", "U03HR", email=["bea@example.com"])
        got = await person_identity.identify(
            org,
            [
                _member("U01ADA", "ada.l@example.org"),
                _member("U02NAMES"),
                _member("U03HR"),
                ParticipantRef("Ada"),
            ],
            scope=SCOPE,
        )
    own = email_keys(org, ["ada.l@example.org"])
    record = email_keys(org, ["ada@example.com"])
    assert got == [
        PersonIdentity(tuple(sorted({*own, *record})), frozenset({"email", "upstream_id"})),
        PersonIdentity(),
        PersonIdentity(),
        PersonIdentity(),
    ]
