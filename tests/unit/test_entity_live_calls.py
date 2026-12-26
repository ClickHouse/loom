"""The live calls of a batch of entity addresses: each address the caller may read a
record of, whose kind binds a live operation in the namespace of the record a read
serves, gets the call a fetch of it carries; an address of a kind that binds none, of
no readable record or held only where the caller cannot read is absent; no key is read
when no readable namespace binds a call; and a batch past MAX_ADDRESSES is refused. The
records a batch of addresses serves are found the same way."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.memory.app import entity_read
from server.memory.domain.entity_kinds import LiveBinding, LiveCall
from tests.unit.principals import acting_as, principal
from tests.unit.test_entity_read import SERVICE, World, _record

BOUND = SERVICE.model_copy(
    update={"live": LiveBinding(registration="inventory", operation="service", key_param="id")}
)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    """`eng` and `ops` readable, `secret` not; only `eng` binds a live call."""
    with acting_as(principal("viewer", namespaces=("eng", "ops"))):
        w = World(monkeypatch)
        w.specs = {"eng": {"service": BOUND}, "secret": {"service": BOUND}}
        yield w


async def test_only_readable_records_of_a_bound_kind_get_a_call(world: World) -> None:
    world.records += [
        _record("eng", "billing", seen=5),
        _record("ops", "billing", seen=1),  # older: the read serves eng's
        _record("ops", "search"),  # ops binds nothing
        _record("secret", "vault"),  # bound, but not readable
    ]

    got = await entity_read.live_calls(
        "acme",
        [
            "entity:service/billing",
            "entity:service/search",
            "entity:service/vault",
            "entity:service/none",
            "not an address",
        ],
    )

    assert got == {"entity:service/billing": LiveCall("inventory", "service", {"id": "billing"})}
    assert all("secret" not in nss for nss, _kind, _keys in world.key_reads)


async def test_the_call_is_that_of_the_record_a_read_serves(world: World) -> None:
    world.records += [_record("eng", "billing", seen=1), _record("ops", "billing", seen=5)]
    # ops's record is the newer, and ops binds nothing.
    assert await entity_read.live_calls("acme", ["entity:service/billing"]) == {}
    served = await entity_read.served_records("acme", ["entity:service/billing"])
    assert served["entity:service/billing"].live is None


async def test_no_key_is_read_where_no_readable_namespace_binds_a_call(world: World) -> None:
    world.specs = {"secret": {"service": BOUND}}
    world.records += [_record("eng", "billing")]

    assert await entity_read.live_calls("acme", ["entity:service/billing"]) == {}
    assert world.key_reads == []


async def test_a_batch_past_its_bound_is_refused(world: World) -> None:
    addresses = [f"entity:service/s{i}" for i in range(entity_read.MAX_ADDRESSES + 1)]
    with pytest.raises(ValueError):
        await entity_read.live_calls("acme", addresses)
    with pytest.raises(ValueError):
        await entity_read.served_records("acme", addresses)


async def test_the_served_records_name_their_namespace_and_call(world: World) -> None:
    world.records += [
        _record("eng", "billing"),
        _record("ops", "search"),
        _record("secret", "vault"),
    ]

    got = await entity_read.served_records(
        "acme", ["entity:service/billing", "entity:service/search", "entity:service/vault"]
    )

    assert {a: (s.record.address, s.record.namespace, s.live) for a, s in got.items()} == {
        "entity:service/billing": (
            "entity:service/billing",
            "eng",
            LiveCall("inventory", "service", {"id": "billing"}),
        ),
        "entity:service/search": ("entity:service/search", "ops", None),
    }
