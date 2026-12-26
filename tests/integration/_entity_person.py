"""A person kind's entity rows written on the real schema, for the erasure cases that
check what a person's erasure removes: the kind registered in namespaces, a record
written by the record writer, a document's mention links to records, and the gates those
writers read opened."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.auth import machines
from server.core import keyed_hash
from server.core.ch import get_client
from server.knowledge.app import item_links_write
from server.knowledge.domain.item_links import (
    STATED_ASSERTER,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.store.item_links import link_row
from server.memory.app import entity_records
from server.memory.domain.entity_kinds import EntitySpec, MatchKeySpec, address_of, record_input
from server.memory.domain.provenance import cli_actor

KIND = "employee"
EMPLOYEE = EntitySpec(
    key_pattern="[a-z][a-z0-9-]{1,40}",
    names=["name"],
    match_keys=[MatchKeySpec(name="email", contact=True), MatchKeySpec(name="handle")],
    person=True,
)
ACTOR = cli_actor("entity-import")
DOC = "kb://notes.md"
AT = datetime(2026, 12, 1, 12, 0)


def open_entity_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fleet's and the link writers' gates open (their own tests check them) and a
    test entity hash key, so no case draws the deployment's."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at_cached", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


def register(ch_client: Any, org: str, *namespaces: str) -> None:
    """KIND accepted in each of `namespaces`."""
    ch_client.insert(
        "loom.namespace_ontology",
        [
            [org, ns, "entity_type", KIND, "accepted", EMPLOYEE.model_dump_json()]
            for ns in namespaces
        ],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )


async def put(
    org: str, ns: str, origin: str, key: str, *, aliases: tuple[str, ...] = (), **values: list[str]
) -> None:
    """One KIND record of `key`, with its match key `values`, written from `origin`."""
    record = record_input(org, KIND, EMPLOYEE, key=key, aliases=aliases, match_values=values)
    out = await entity_records.put_records(
        org, ns, KIND, origin, [record], actor=ACTOR, source_class="external"
    )
    assert out.written == 1, out


async def mention(org: str, ns: str, *keys: str) -> None:
    """DOC in `ns` mentions the KIND record of each of `keys`."""
    rows = [
        link_row(
            ItemRef(org, ns, DOC, 1),
            LinkAssertion(
                "mentions", DOC, address_of(KIND, k), Basis.STATED, Authority.LEAD, STATED_ASSERTER
            ),
            Writer(actor="human:ana", source_class="derived", user_id="ana"),
            asserted_at=AT,
            version=1,
        )
        for k in keys
    ]
    await get_client().insert("loom.item_links", rows)
